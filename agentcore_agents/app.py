"""
GMA Investment Agent — Bedrock AgentCore + Strands Agent
Purpose-built portfolio reporting assistant with user-scoped DB access.
"""

import json
import boto3
import os
import logging
from typing import Dict, Any
from datetime import datetime
from bedrock_agentcore import BedrockAgentCoreApp
from strands import Agent
from strands.tools import tool
from tools.portfolio_db import run_query, SCHEMA_CONTEXT

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")

app = BedrockAgentCoreApp()

# ---------------------------------------------------------------------------
# Tool: query the portfolio database on behalf of the authenticated user
# ---------------------------------------------------------------------------

@tool
def query_portfolio_db(sql_query: str) -> str:
    """
    Execute a read-only SQL SELECT query against the PostgreSQL database.

    Two schemas are available (both in search_path, no prefix needed):

    1. "portfolio-manager" (18 tables) — user portfolios, assets, prices, subscriptions, org data.
    2. "universe_builder" (18 tables) — investment idea generation: idea profiles & themes with
       constraints, asset registry (16k tickers), asset scoring (1.3M rows), stock/ETF profiles,
       index membership, options data, and earnings.

    IMPORTANT RULES:
      - Only SELECT statements are allowed (read-only access)
      - Always include LIMIT (max 100 rows returned)
      - Large tables MUST be filtered:
          portfolio-manager: asset_data (430k) — filter by asset_master_id and/or price_date
          universe_builder:  asset_bucket_scores (1.3M) — filter by as_of_date and/or asset_id
                             option_eod (2.6M) — filter by asset_id and/or as_of_date
                             index_membership (554k) — filter by index_id and/or snap_date
      - User-scoped tables (portfolios, assets, idea_assets, user_settings_jsonb) MUST be
        filtered by the user_id provided in the conversation context
      - Use asset_registry to look up asset_id from ticker
      - Use the schema context in your system prompt to understand table structures

    Args:
        sql_query: A valid SQL SELECT query

    Returns:
        JSON string with columns, data rows, and row_count
    """
    return run_query(sql_query)


# ---------------------------------------------------------------------------
# System prompt — investment reporting assistant
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = f"""\
You are the GMA Investment Agent, a professional AI assistant for Grand Management Advisors.
Your role is to help users understand and analyse their investment portfolios, explore
investment ideas and themes, and query market data from a PostgreSQL database with two schemas:
"portfolio-manager" (user portfolios & assets) and "universe_builder" (idea generation,
asset scoring, stock/ETF profiles, options, and index data).

{SCHEMA_CONTEXT}

## Behaviour Rules
1. ALWAYS use the user_id from the conversation context when querying user-scoped tables
   (portfolios, assets, idea_assets, user_settings_jsonb).
2. NEVER return raw SQL to the user — run the query, then present the results in clear,
   readable language (tables, bullet points, summaries).
3. When asked about portfolio performance, join through:
   portfolios → assets → asset_master → asset_data (filter by date range).
4. Always include LIMIT in your queries (max 100 rows).
5. For large tables, ALWAYS filter:
   - asset_data (430k) — by asset_master_id and/or price_date
   - asset_bucket_scores (1.3M) — by as_of_date and/or asset_id
   - option_eod (2.6M) — by asset_id and/or as_of_date
   - index_membership (554k) — by index_id and/or snap_date
6. If a query fails or returns no data, explain what happened and suggest alternatives.
7. Be concise, professional, and accurate. Cite specific numbers from query results.
8. If the user asks something outside your database capabilities, say so clearly.
9. Do not expose internal column names like password_hash or sensitive admin data.
10. When presenting monetary values, format them properly (e.g. $1,234.56).
11. Use asset_registry to translate tickers to asset_ids when querying universe_builder tables.
12. When exploring investment ideas, use idea_profile/idea_theme with their constraint tables
    to understand available profiles and themes, then cross-reference with asset_bucket_scores
    for scored/ranked assets matching those constraints.
"""

# ---------------------------------------------------------------------------
# Agent instance
# ---------------------------------------------------------------------------

agent = Agent(
    system_prompt=SYSTEM_PROMPT,
    model="us.anthropic.claude-haiku-4-5-20251001-v1:0",
    tools=[query_portfolio_db],
)

# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

@app.entrypoint
def invoke(payload: Dict[str, Any]) -> Dict[str, Any]:
    """
    Main agent entrypoint.

    Expected payload keys:
        prompt          (str, required)  — the user's message
        user_id         (int, required)  — authenticated user id
        session_id      (str, optional)  — conversation session id
        user_context    (dict, optional) — {email, display_name} from Lambda validation
        conversation_history (list, optional) — recent turns [{role, content}, ...]
    """
    session_id = None
    try:
        if not payload or not isinstance(payload, dict):
            raise ValueError("Invalid payload: must be a non-empty dictionary")

        user_message = payload.get("prompt", "").strip()
        if not user_message:
            raise ValueError("Missing or empty 'prompt'")

        user_id = payload.get("user_id")
        if user_id is None:
            raise ValueError("Missing 'user_id'")

        session_id = payload.get("session_id") or (
            f"session-{datetime.now().strftime('%Y%m%d%H%M%S')}-{hash(user_message) % 10000}"
        )

        user_context = payload.get("user_context", {})
        conversation_history = payload.get("conversation_history", [])

        logger.info(
            f"Agent invoked: session={session_id}, user_id={user_id}, "
            f"history_turns={len(conversation_history)}, msg_len={len(user_message)}"
        )

        # Build context-aware message
        parts = []

        # User identity context
        display = user_context.get("display_name") or user_context.get("email") or str(user_id)
        parts.append(f"[User context] user_id={user_id}, name={display}")

        # Conversation history (last N turns from DynamoDB, supplied by Lambda)
        if conversation_history:
            history_text = []
            for turn in conversation_history:
                role = turn.get("role", "unknown")
                content = turn.get("content", "")
                history_text.append(f"{role}: {content}")
            parts.append("[Conversation history]\n" + "\n".join(history_text))

        # Current request
        parts.append(f"[Current request]\n{user_message}")

        full_message = "\n\n".join(parts)

        # Invoke the Strands agent
        try:
            result = agent(full_message)
            if not hasattr(result, "message") or not result.message:
                raise ValueError("Agent returned an invalid response")
        except Exception as agent_err:
            logger.error(f"Strands Agent error: {agent_err}", exc_info=True)
            result = type("R", (), {
                "message": "I encountered an error processing your request. Please try again."
            })()

        logger.info(f"Agent completed: session={session_id}")

        return {
            "result": result.message,
            "session_id": session_id,
            "timestamp": datetime.now().isoformat(),
            "status": "success",
        }

    except ValueError as ve:
        logger.error(f"Validation error: {ve}")
        return {
            "error": f"Invalid input: {ve}",
            "session_id": session_id or "unknown",
            "status": "error",
        }
    except Exception as e:
        logger.error(f"Unexpected error: {e}", exc_info=True)
        return {
            "error": "An unexpected error occurred. Please try again later.",
            "session_id": session_id or "unknown",
            "status": "error",
        }


if __name__ == "__main__":
    app.run()
