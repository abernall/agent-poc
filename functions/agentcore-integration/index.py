"""
GMA Investment Agent — Lambda Orchestrator
Validates users against RDS, manages sessions in DynamoDB,
invokes AgentCore Runtime, and logs to audit table.
"""

import json
import boto3
import os
import time
import uuid
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Lazy imports for db_utils (may fail if psycopg2 not bundled yet)
db_utils = None

CORS_HEADERS = {
    "Content-Type": "application/json",
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,X-Api-Key,X-Session-ID,X-User-ID",
    "Access-Control-Allow-Methods": "POST,OPTIONS",
}

# DynamoDB resources (initialized once per Lambda container)
_dynamodb = None
_sessions_table = None
_audit_table = None


def _get_dynamodb():
    global _dynamodb, _sessions_table, _audit_table
    if _dynamodb is None:
        _dynamodb = boto3.resource("dynamodb", region_name=os.environ.get("REGION", "us-east-1"))
        _sessions_table = _dynamodb.Table(os.environ["SESSIONS_TABLE"])
        _audit_table = _dynamodb.Table(os.environ["AUDIT_TABLE"])
    return _sessions_table, _audit_table


def _get_db_utils():
    global db_utils
    if db_utils is None:
        import db_utils as _db
        db_utils = _db
    return db_utils


def lambda_handler(event: Dict[str, Any], context) -> Dict[str, Any]:
    request_id = context.aws_request_id
    start_time = time.time()
    logger.info(f"Request {request_id}")

    try:
        # ── Parse request ───────────────────────────────────────
        body = event.get("body", "{}")
        if isinstance(body, str):
            try:
                body_data = json.loads(body)
            except json.JSONDecodeError:
                return _error(400, "Invalid JSON in request body", request_id)
        else:
            body_data = body or {}

        user_id = body_data.get("user_id")
        prompt = body_data.get("prompt", "").strip()
        session_id = body_data.get("session_id") or str(uuid.uuid4())

        # ── Validate required fields ────────────────────────────
        if user_id is None:
            return _error(400, "user_id is required", request_id)
        try:
            user_id = int(user_id)
        except (TypeError, ValueError):
            return _error(400, "user_id must be an integer", request_id)

        if not prompt:
            return _error(400, "prompt is required and cannot be empty", request_id)
        prompt = prompt[:2000]

        # ── Validate user against RDS ───────────────────────────
        try:
            utils = _get_db_utils()
            user_context = utils.validate_user(user_id)
            if user_context is None:
                return _error(404, "User not found", request_id)
        except ValueError as ve:
            return _error(403, str(ve), request_id)
        except (ConnectionError, ImportError, Exception) as e:
            # DB unavailable — allow request through with basic context
            logger.warning(f"User validation skipped (DB unavailable): {e}")
            user_context = {
                "id": user_id,
                "email": "unknown",
                "display_name": f"User {user_id}",
                "db_validated": False,
            }

        # ── Load conversation history from DynamoDB ─────────────
        conversation_history = _load_session(session_id)

        # ── Invoke AgentCore Runtime ────────────────────────────
        agent_runtime_arn = os.environ.get("AGENTCORE_RUNTIME_ARN", "TBD")
        if agent_runtime_arn == "TBD":
            return _error(503, "Agent runtime not deployed yet", request_id)

        bedrock_agentcore = boto3.client(
            "bedrock-agentcore",
            region_name=os.environ.get("REGION", "us-east-1"),
        )

        payload = json.dumps({
            "prompt": prompt,
            "user_id": str(user_id),
            "session_id": session_id,
            "user_context": user_context,
            "conversation_history": conversation_history,
        }).encode("utf-8")

        logger.info(f"Invoking AgentCore: user={user_id}, session={session_id}")
        response = bedrock_agentcore.invoke_agent_runtime(
            agentRuntimeArn=agent_runtime_arn,
            runtimeSessionId=request_id,
            payload=payload,
            qualifier="DEFAULT",
        )

        # ── Process response ────────────────────────────────────
        agent_response = ""
        if "response" in response and response["response"]:
            for chunk in response["response"]:
                if isinstance(chunk, bytes):
                    agent_response += chunk.decode("utf-8")
                else:
                    agent_response += str(chunk)

        if not agent_response:
            return _error(500, "Empty response from agent", request_id)

        try:
            parsed = json.loads(agent_response)
            final_response = parsed.get("result", agent_response)
            status = parsed.get("status", "success")
        except json.JSONDecodeError:
            final_response = agent_response
            status = "success"

        # Ensure final_response is a string for storage/slicing
        if not isinstance(final_response, str):
            final_response = json.dumps(final_response)

        # ── Store session messages ──────────────────────────────
        now = datetime.now(timezone.utc).isoformat()
        _store_session_message(session_id, str(user_id), now, "user", prompt)
        _store_session_message(session_id, str(user_id), now + "Z", "assistant", final_response)

        # ── Audit log ───────────────────────────────────────────
        duration_ms = int((time.time() - start_time) * 1000)
        _log_audit(request_id, str(user_id), prompt, final_response, "success", duration_ms)

        logger.info(f"Completed request {request_id} in {duration_ms}ms")

        return {
            "statusCode": 200,
            "headers": CORS_HEADERS,
            "body": json.dumps({
                "response": final_response,
                "session_id": session_id,
                "user_id": user_id,
                "timestamp": now,
                "status": status,
            }),
        }

    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        duration_ms = int((time.time() - start_time) * 1000)
        _log_audit(request_id, str(body_data.get("user_id", "")), "", "", "error", duration_ms)
        return _error(500, "Internal server error", request_id)


# ── Helpers ─────────────────────────────────────────────────────


def _error(status_code: int, message: str, request_id: str) -> Dict[str, Any]:
    return {
        "statusCode": status_code,
        "headers": CORS_HEADERS,
        "body": json.dumps({
            "error": message,
            "request_id": request_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "status": "error",
        }),
    }


def _load_session(session_id: str, limit: int = 10) -> List[Dict[str, str]]:
    """Load the last N conversation turns from DynamoDB."""
    try:
        sessions_table, _ = _get_dynamodb()
        resp = sessions_table.query(
            KeyConditionExpression="session_id = :sid",
            ExpressionAttributeValues={":sid": session_id},
            ScanIndexForward=True,
            Limit=limit * 2,  # user + assistant per turn
        )
        history = []
        for item in resp.get("Items", []):
            history.append({
                "role": item.get("role", ""),
                "message": item.get("message", ""),
                "timestamp": item.get("timestamp", ""),
            })
        return history[-limit * 2:]  # keep last N turns
    except Exception as e:
        logger.warning(f"Failed to load session: {e}")
        return []


def _store_session_message(session_id: str, user_id: str, ts: str, role: str, message: str):
    """Store a single message in the sessions table."""
    try:
        sessions_table, _ = _get_dynamodb()
        ttl = int(time.time()) + (30 * 24 * 60 * 60)  # 30 days
        sessions_table.put_item(Item={
            "session_id": session_id,
            "timestamp": ts,
            "user_id": user_id,
            "role": role,
            "message": message[:5000],
            "ttl": ttl,
        })
    except Exception as e:
        logger.warning(f"Failed to store session message: {e}")


def _log_audit(request_id: str, user_id: str, prompt: str, response: str, status: str, duration_ms: int):
    """Log request to the audit table."""
    try:
        _, audit_table = _get_dynamodb()
        ttl = int(time.time()) + (90 * 24 * 60 * 60)  # 90 days
        audit_table.put_item(Item={
            "request_id": request_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "user_id": user_id,
            "action": "agent_invocation",
            "request_body": json.dumps({"prompt": prompt[:200]}),
            "response_summary": response[:500] if response else "",
            "status": status,
            "duration_ms": duration_ms,
            "ttl": ttl,
        })
    except Exception as e:
        logger.warning(f"Failed to log audit: {e}")
