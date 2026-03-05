"""
Portfolio Database Tool for the GMA Investment Agent.
User-scoped, read-only PostgreSQL queries against the portfolio-manager schema.
"""

import json
import re
import boto3
import psycopg2
import psycopg2.extras
import os
import logging
from typing import Optional

logger = logging.getLogger(__name__)

AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
RDS_SECRET_ID = os.environ.get("RDS_SECRET_ARN", "agentcore/rds-credentials")
SCHEMA = "portfolio-manager"
SCHEMA_UB = "universe_builder"
QUERY_TIMEOUT_MS = 10_000
MAX_ROWS = 100

# Tables that contain per-user data and MUST be filtered by the user's id
USER_SCOPED_TABLES = {"portfolios", "assets", "idea_assets", "user_settings_jsonb"}

FORBIDDEN_PATTERNS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|GRANT|REVOKE|"
    r"EXECUTE|CALL|COPY|DO|LOCK|VACUUM|REINDEX|CLUSTER|COMMENT|"
    r"SET\s+ROLE|SET\s+SESSION)\b",
    re.IGNORECASE,
)

SCHEMA_CONTEXT = """
Database: PostgreSQL 17.4 — Schema: "portfolio-manager" (18 tables)

Core tables:
  users: id(int PK), username, email, password_hash, is_premium, is_activated, is_admin, is_locked, is_tester, display_name, created_at, updated_at
  org: org_id(bigint PK), name, status, billing_customer_id, created_at, updated_at
  org_member: org_id(FK→org), user_id(FK→users), role, status, created_at

Portfolio & Asset tables:
  portfolios: id(int PK), user_id(int FK→users), name, created_at, updated_at
  assets: id(int PK), portfolio_id(int FK→portfolios), asset_master_id(int FK→asset_master), description, weight, w_min, w_max, asset_type, created_at, updated_at
  asset_master: id(int PK), ticker, data_from, data_to
  asset_data: id(int PK), asset_master_id(int FK→asset_master), price_date(date), price(numeric), raw_return(numeric), volume(numeric)  *** 430k+ rows — ALWAYS filter by asset_master_id and/or date range ***
  idea_assets: id(bigint PK), user_id(bigint FK→users), idea_id, ticker, description, asset_type, name, asset_id, sector, rank, composite, liquidity, valuation, quality_growth, options_activity, efficiency, scale, tracking_fit, structure, income, listing_country, beta, created_at, updated_at

Subscription & Billing:
  plan: plan_id(bigint PK), code, name, seat_limit, admin_limit, price_cents, currency, billing_period, is_active, stripe_price_id
  org_subscription: org_subscription_id(bigint PK), org_id(FK→org), plan_id(FK→plan), status, starts_at, ends_at, stripe_subscription_id
  org_invoice: org_invoice_id(bigint PK), org_id(FK→org), stripe_invoice_id, status, amount_due, amount_paid, currency, hosted_invoice_url
  stripe_subscription: stripe_subscription_id(text PK), org_subscription_id, org_id, status, current_period_start, current_period_end

Settings & Admin:
  user_settings_jsonb: user_id(int FK→users), settings(jsonb), updated_at
  admin_settings: id(int PK), settings(jsonb), updated_at
  admin_activity_logs: id(int PK), admin_id, action_type, action_details(jsonb), timestamp, ip_address
  admin_sent_emails: id(int PK), admin_id, audience, subject, body_html, recipients_count

Invitations:
  member_invitations: invitation_id(bigint PK), org_id, full_name, email, url, status
  my_invitations: invitation_id(bigint PK), share_id, share_type, user_id(FK→users), share_recipient, share_token, share_status

Key relationships:
  portfolios.user_id → users.id (user owns portfolios)
  assets.portfolio_id → portfolios.id (portfolio contains assets)
  assets.asset_master_id → asset_master.id (asset references master data)
  asset_data.asset_master_id → asset_master.id (price history for an asset)
  idea_assets.user_id → users.id
  To get a user's asset performance: users → portfolios → assets → asset_master → asset_data

Rules:
  - Portfolio PK is "id", name column is "name" (NOT portfolio_name)
  - Always include LIMIT (max 100 rows returned)
  - asset_data is huge — always filter by asset_master_id and/or price_date range
  - User-scoped tables (portfolios, assets, idea_assets, user_settings_jsonb) must be filtered by user_id

--- Schema: "universe_builder" (18 tables) ---

Idea Generation tables:
  idea_profile: profile_id(bigint PK), profile_code(text), name(text), description(text), risk_level(text), investment_horizon(text), is_active(bool), created_at(timestamptz)
  idea_profile_constraint: profile_constraint_id(bigint PK), profile_id(bigint → idea_profile), asset_type(text), listing_country(text), benchmark_id(bigint), sector_code(text), industry_code(text), etf_category_code(text), count(int), extra(jsonb — thresholds like min_liquidity, min_valuation, max_beta, etc.)
  idea_theme: theme_id(bigint PK), theme_code(text), name(text), description(text), is_active(bool), created_at(timestamptz)
  idea_theme_constraint: theme_constraint_id(bigint PK), theme_id(bigint → idea_theme), asset_type(text), listing_country(text), benchmark_id(bigint), sector_code(text), industry_code(text), etf_category_code(text), count(int), extra(jsonb)

Asset Reference tables:
  asset_registry: asset_id(bigint PK), asset_type(text), ticker(text), exchange(text), exchange_mic(text), listing_country(text), sector(text), industry(text), etf_category_vendor(text), name(text), is_receipt(bool), receipt_type(text)  *** 16k rows ***
  asset_bucket_scores: as_of_date(date), bucket_type(text), bucket_id(text), asset_id(bigint), asset_type(text), rank(int), percentile(numeric), composite(numeric), liquidity(numeric), valuation(numeric), quality_growth(numeric), options_activity(numeric), efficiency(numeric), scale(numeric), tracking_fit(numeric), structure(numeric), income(numeric), beta(numeric), dividend_yield(numeric), p_dividend_yield(numeric), details(jsonb)  *** 1.3M rows — ALWAYS filter by as_of_date and/or asset_id ***

Stock & ETF Profiles:
  stock_profile: asset_id(bigint PK), ISIN, CUSIP, MarketCapitalization, EBITDA, PERatio, PEGRatio, Beta, DividendYield, DividendShare, EPS, BookValue, 52WeekHigh, 52WeekLow, 50DayMA, 200DayMA, SharesOutstanding, AnalystTargetPrice, AnalystRatingBuy/Hold/Sell/StrongBuy/StrongSell, etc. (55+ columns)  *** 9.5k rows ***
  etf_profile: asset_id(bigint PK), ISIN, Company_Name, Index_Name, NetExpenseRatio, TotalAssets, Holdings_Count, Sector_Weights(jsonb), Top_10_Holdings(jsonb), Beta, etc.  *** 6.7k rows ***

Index tables:
  index_profile: index_id(bigint PK), code(text), name(text), country(text), exchange(text), has_components(bool), components_count(int)  *** 925 rows ***
  index_membership: index_id(bigint), snap_date(date), symbol(text), asset_id(bigint), component_name(text), weight(numeric), sector(text), industry(text)  *** 554k rows — filter by index_id and/or snap_date ***

Options tables:
  option_profile: asset_id(bigint), contract(text), underlying_symbol(text), exp_date(date), type(text), strike(numeric), exchange(text)  *** 292k rows ***
  option_eod: asset_id(bigint), as_of_date(date), underlying_last(numeric), volume(int), open_interest(int), implied_volatility(numeric), delta/gamma/theta/vega/rho(numeric)  *** 2.6M rows — ALWAYS filter by asset_id and/or as_of_date ***
  option_vendor_status: *** 321k rows ***

Other:
  etf_index_score: index_id, as_of_date, asset_id, tracking_fit, etc.  *** 28k rows ***
  stock_earnings_quarterly: asset_id, date, epsActual, epsEstimate, epsDifference, surprisePercent  *** 53k rows ***
  exchange_ref, exchange_vendor_map, etf_index_top5: reference/lookup tables

universe_builder Rules:
  - asset_bucket_scores (1.3M rows) — ALWAYS filter by as_of_date and/or asset_id
  - option_eod (2.6M rows) — ALWAYS filter by asset_id and/or as_of_date
  - index_membership (554k rows) — ALWAYS filter by index_id and/or snap_date
  - option_profile (292k rows) — filter by underlying_symbol or asset_id
  - Use asset_registry to look up asset_id from ticker
  - idea_profile_constraint.extra and idea_theme_constraint.extra contain jsonb scoring thresholds
"""

_db_credentials: Optional[dict] = None


def _get_credentials() -> dict:
    global _db_credentials
    if _db_credentials is None:
        secrets = boto3.client("secretsmanager", region_name=AWS_REGION)
        resp = secrets.get_secret_value(SecretId=RDS_SECRET_ID)
        _db_credentials = json.loads(resp["SecretString"])
        logger.info("Retrieved RDS credentials from Secrets Manager")
    return _db_credentials


def _validate_query(sql: str) -> str:
    """Return error message if query is invalid, empty string if OK."""
    stripped = sql.strip().rstrip(";").strip()
    if not stripped.upper().startswith("SELECT"):
        return "Only SELECT statements are allowed."
    match = FORBIDDEN_PATTERNS.search(stripped)
    if match:
        return f"Forbidden SQL keyword: {match.group(0)}"
    return ""


def _get_connection():
    creds = _get_credentials()
    conn = psycopg2.connect(
        host=creds["host"],
        port=creds.get("port", 5432),
        user=creds["username"],
        password=creds["password"],
        dbname=creds.get("dbname", "postgres"),
        connect_timeout=10,
        options=f"-c statement_timeout={QUERY_TIMEOUT_MS}",
    )
    conn.set_session(readonly=True, autocommit=True)
    return conn


def run_query(sql: str) -> str:
    """Execute a validated read-only query. Returns JSON string."""
    error = _validate_query(sql)
    if error:
        return json.dumps({"error": error})

    conn = None
    try:
        conn = _get_connection()
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(f'SET search_path TO "{SCHEMA}", {SCHEMA_UB}, public;')
        cur.execute(sql)

        rows = cur.fetchmany(MAX_ROWS)
        columns = [desc[0] for desc in cur.description] if cur.description else []
        row_count = cur.rowcount

        results = []
        for row in rows:
            results.append(
                {k: str(v) if not isinstance(v, (str, int, float, bool, type(None))) else v
                 for k, v in row.items()}
            )

        cur.close()
        truncated = row_count > MAX_ROWS
        output = {
            "columns": columns,
            "data": results,
            "row_count": min(row_count, MAX_ROWS),
            "truncated": truncated,
        }
        if truncated:
            output["warning"] = f"Results truncated to {MAX_ROWS} rows out of {row_count}."
        return json.dumps(output, default=str)

    except psycopg2.errors.QueryCanceled:
        return json.dumps({"error": f"Query timed out ({QUERY_TIMEOUT_MS}ms). Use a more specific filter."})
    except psycopg2.Error as e:
        logger.error(f"DB error: {e}")
        return json.dumps({"error": f"Database error: {str(e).strip()[:200]}"})
    finally:
        if conn:
            conn.close()
