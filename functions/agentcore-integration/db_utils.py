"""
RDS connection helpers for the Lambda orchestrator.
Provides user validation against the gmadvisors PostgreSQL database.
"""

import json
import boto3
import psycopg2
import psycopg2.extras
import os
import logging
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)

_rds_credentials: Optional[dict] = None
_connection = None


def get_rds_credentials() -> dict:
    """Retrieve RDS credentials from Secrets Manager (cached in memory)."""
    global _rds_credentials
    if _rds_credentials is None:
        region = os.environ.get('REGION', 'us-east-1')
        secret_id = os.environ.get('RDS_SECRET_ARN', 'agentcore/rds-credentials')
        secrets = boto3.client('secretsmanager', region_name=region)
        resp = secrets.get_secret_value(SecretId=secret_id)
        _rds_credentials = json.loads(resp['SecretString'])
        logger.info("Retrieved RDS credentials from Secrets Manager")
    return _rds_credentials


def get_connection():
    """Get or create a read-only PostgreSQL connection (reused across invocations)."""
    global _connection
    if _connection is None or _connection.closed:
        creds = get_rds_credentials()
        _connection = psycopg2.connect(
            host=creds['host'],
            port=creds.get('port', 5432),
            user=creds['username'],
            password=creds['password'],
            dbname=creds.get('dbname', 'postgres'),
            connect_timeout=10,
            options='-c statement_timeout=5000',
        )
        _connection.set_session(readonly=True, autocommit=True)
        logger.info("Established RDS connection")
    return _connection


def validate_user(user_id: int) -> Optional[Dict[str, Any]]:
    """Validate that a user exists and is activated in the RDS users table.

    Args:
        user_id: Integer user ID from the request.

    Returns:
        Dict with user info (id, email, display_name) if valid.
        None if user not found.

    Raises:
        ValueError: If user exists but is_activated is False or is_locked is True.
        ConnectionError: If RDS is unreachable.
    """
    try:
        conn = get_connection()
    except Exception as e:
        logger.error(f"RDS connection failed: {e}")
        raise ConnectionError(f"Database unavailable: {e}")

    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    try:
        cur.execute('SET search_path TO "portfolio-manager", public;')
        cur.execute(
            'SELECT id, email, display_name, is_activated, is_locked '
            'FROM users WHERE id = %s LIMIT 1;',
            (user_id,)
        )
        row = cur.fetchone()
    finally:
        cur.close()

    if row is None:
        return None

    if not row.get('is_activated', False):
        raise ValueError("User account is not activated")

    if row.get('is_locked', False):
        raise ValueError("User account is locked")

    return {
        "id": row['id'],
        "email": row.get('email', ''),
        "display_name": row.get('display_name', ''),
    }
