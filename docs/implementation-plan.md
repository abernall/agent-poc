# Grand Management Advisors - AI Investment Reporting Agent Implementation Plan

## Executive Summary

This project delivers a Proof of Concept (POC) for an AWS Bedrock-powered reporting agent within Grand Management Advisors' existing finance and analytics platform. The agent orchestrates multiple internal analytics tools connected to a PostgreSQL RDS database (20 tables), generates structured one-page investment reports via a chat-based interface, and outputs a downloadable PDF report mapped to a provided template. The system enforces strict guardrails to prevent hallucination, misinformation, and unauthorized data exposure. A RAG pipeline using Amazon OpenSearch and Bedrock Knowledge Bases enriches report outputs with additional domain context. The POC targets 1-2 report types over a 5-week timeline.

---

## 1. Scope

### 1.1 Project Focus
- **Primary Objective:** Deploy a user-specific conversational reporting agent that synthesizes data from an existing PostgreSQL RDS into concise, compliant investment reports
- **Key Components:**
  - Backend agent orchestration via AWS Bedrock AgentCore
  - Cross-account RDS connectivity (gmadvisors account → revstar-access account)
  - RAG pipeline with OpenSearch and Bedrock Knowledge Bases for supplemental context
  - Downloadable PDF report output mapped to a client-provided template
  - Per-user session memory and conversation history

### 1.2 Responsibilities

**RevStar (Development Team):**
- Backend Services: API Gateway, Lambda orchestrator, Bedrock AgentCore agent
- Data Integration: Cross-account RDS read-only access, query generation tools
- RAG Pipeline: OpenSearch index, Bedrock Knowledge Bases configuration
- AI/ML: Prompt engineering, guardrails, report generation logic
- Security: Cross-account IAM, VPC peering, read-only database access

**Grand Management Advisors (Client):**
- Provides chat UI implementation
- Provides PDF report template
- Provides access to existing RDS instance and AWS account
- Provides sample data and report validation
- Creates internal Flask gateway endpoints in InvestLens (API key-protected, accepting explicit `user_id`)
- Creates InvestLens Flask route to invoke the agent, passing `user_id` from session

---

## 2. High-Level Architecture

### 2.1 Core Components
- **Authentication:** InvestLens-invoked flow — the Flask app (App Runner) authenticates the end user via its own session, then invokes the agent passing the `user_id` explicitly. The agent authenticates back to InvestLens internal endpoints using a shared API key stored in Secrets Manager. No separate Cognito user pool is required.
- **API Gateway:** RESTful endpoints with API key validation and CORS support
- **Lambda Orchestrator:** Bridge between API Gateway and AgentCore Runtime
- **AI Agent Runtime:** Amazon Bedrock AgentCore (ECS Container) with Strands Agent framework
- **Foundation Models:** Claude Sonnet 4.5 (primary), Amazon Nova (fallback evaluation)
- **Guardrails:** Bedrock guardrails for financial data protection and response validation
- **Prompt Versioning:** Managed prompt templates for report types
- **RAG Pipeline:** OpenSearch + Bedrock Knowledge Bases for domain context enrichment
- **Storage:**
  - PostgreSQL RDS (gmadvisors account): Source data - 18 tables in `portfolio-manager` schema
  - DynamoDB: Session memory, conversation history, request/response audit logs
  - S3: Generated PDF reports, Knowledge Base source documents, prompt logging
- **Monitoring:** CloudWatch logging

### 2.2 System Flow
```
User (logged into InvestLens on App Runner)
          ↓
InvestLens Flask App (user authenticated via session cookie)
          ↓
Flask invocation route → passes user_id + prompt → API Gateway (x-api-key) → Lambda Orchestrator
                                                                                     ↓
                                                                         AgentCore Runtime (ECS)
                                                                                     ↓
                                    ┌────────────────────────┬───────────────────────┼──────────────────────┐
                                    ↓                        ↓                       ↓                      ↓
                            Query-Generating          InvestLens Gateway       RAG Search             Memory & Tools
                               Worker                (shared secret +         (OpenSearch +           (Session History,
                                 ↓                    user_id)                Knowledge Bases)         User Context)
                                 ↓                        ↓                       ↓                      ↓
                          PostgreSQL RDS          Flask analytics routes    Additional Context     DynamoDB Sessions
                        (gmadvisors account       (Markowitz, performance,  enrichment
                         via VPC peering)          factor exposure, etc.)
                                 ↓                        ↓                       ↓                      ↓
                                 └────────────────────────┴───────────────────────┼──────────────────────┘
                                                                                  ↓
                                                                    Bedrock AI (Claude Sonnet 4.5)
                                                                      + Guardrails Validation
                                                                      + Prompt Versioning
                                                                                  ↓
                                                                        Response Generation
                                                                                  ↓
                                                           ┌──────────────────────┼──────────────────┐
                                                           ↓                      ↓                  ↓
                                                     PDF Generation         DynamoDB Logging    Prompt Logging (S3)
                                                     (S3 storage)
                                                           ↓
                                                  InvestLens UI ← Report Popup (downloadable PDF)
```

### 2.3 Cross-Account Architecture
```
┌─────────────────────────────────────┐     ┌─────────────────────────────────────┐
│  gmadvisors Account                 │     │  revstar-access Account             │
│                                     │     │                                     │
│  ┌───────────────────────────────┐  │     │                                     │
│  │  PostgreSQL RDS               │  │     │  ┌───────────────────────────────┐  │
│  │                               │  │     │  │  Bedrock AgentCore Runtime    │  │
│  │  Schema: portfolio-manager    │  │     │  │  Lambda Orchestrator          │  │
│  │  Tables: 18                   │  │     │  │  API Gateway + API Key Auth   │  │
│  │  Routines: 3                  │  │     │  │  OpenSearch (RAG)             │  │
│  │  Sequences: 6                 │  │     │  │  Bedrock Knowledge Bases      │  │
│  │                               │  │     │  │  DynamoDB (sessions/logs)     │  │
│  └──────────┬────────────────────┘  │     │  │  S3 (artifacts/KB sources)    │  │
│             │                       │     │  │  CloudWatch                   │  │
│             │   VPC Peering /       │     │  └──────────┬────────────────────┘  │
│             └───PrivateLink─────────┼─────┼─────────────┘                       │
│                                     │     │                                     │
│  IAM Role: revstar-rds-access       │     │  IAM Role: AgentCore execution      │
└─────────────────────────────────────┘     └─────────────────────────────────────┘
```

### 2.4 InvestLens Gateway Integration

The agent is invoked from InvestLens (Flask/App Runner), which passes the `user_id` from its session. The agent calls back to InvestLens internal endpoints (`/api/internal/optimize`, `/api/internal/performance`, `/api/internal/factor-exposure`) secured with a shared API key stored in Secrets Manager. No Cognito required.

---

## 3. Data Flow

### 3.1 Database Schema (Source - gmadvisors RDS)

The agent reads from the `portfolio-manager` schema in PostgreSQL. Key tables relevant to reporting:

```yaml
Core Entity Tables:
  - users                    # User accounts and profiles
  - org                      # Organization records
  - org_member               # Organization membership mappings

Portfolio & Asset Tables:
  - portfolios               # User portfolio definitions and settings
  - assets                   # Asset holdings within portfolios
  - asset_master             # Master asset reference data (filterable by Asset Master ID)
  - asset_data               # Asset performance and analytics data
  - idea_assets              # Researched/suggested asset ideas

Subscription & Billing:
  - plan                     # Subscription plan definitions
  - org_subscription         # Organization subscription status
  - org_invoice              # Billing and invoice records
  - stripe_subscription      # Stripe payment integration

User Settings & Activity:
  - user_settings_jsonb      # Per-user configuration and preferences (JSONB)
  - admin_settings           # Platform admin configuration
  - admin_activity_logs      # Admin audit trail
  - admin_sent_emails        # Email communication logs

Invitations:
  - member_invitations       # Organization member invitations
  - my_invitations           # User-facing invitation records
```

### 3.2 Report Input Schema

```json
{
  "user_id": "uuid",
  "report_type": "enum[portfolio_summary|portfolio_analytics]",
  "filters": {
    "asset_master_id": "uuid (optional)",
    "portfolio_id": "uuid (optional)",
    "date_range": {
      "start": "ISO8601 (optional)",
      "end": "ISO8601 (optional)"
    }
  },
  "user_message": "string (chat input from UI)",
  "session_id": "uuid (for conversation continuity)",
  "selected_tools": ["array of tool identifiers the user chose"],
  "selected_options": ["array of UI options/parameters selected"]
}
```

### 3.3 Report Output Schema

```json
{
  "report_id": "uuid",
  "user_id": "uuid",
  "report_type": "string",
  "session_id": "uuid",
  "report": {
    "title": "string",
    "sections": [
      {
        "heading": "string",
        "content": "string",
        "data_points": [
          {
            "label": "string",
            "value": "string|number",
            "source_table": "string"
          }
        ]
      }
    ],
    "conclusions": ["array of key takeaways"],
    "warnings": ["array of caveats or limitations"],
    "generated_at": "ISO8601"
  },
  "metadata": {
    "model_version": "string",
    "model_temperature": "number",
    "tables_queried": ["array of source tables used"],
    "rag_sources_used": "boolean",
    "guardrail_flags": ["array of any triggered guardrail rules"]
  },
  "ui_actions": {
    "buttons": [
      {
        "id": "string",
        "label": "string",
        "action": "string",
        "enabled": "boolean"
      }
    ],
    "popup_config": {
      "auto_open": true,
      "title": "string",
      "pdf_download_url": "string (pre-signed S3 URL for PDF download)"
    }
  }
}
```

### 3.4 Processing Pipeline

1. **Authentication:** API key validation (API Gateway) + `user_id` passed from InvestLens session
2. **Rate Limit Check:** Verify user has not triggered report generation more than 5 times in 5 seconds; reject with message if exceeded
3. **Session Resolution:** Load user session/history from DynamoDB by `user_id` + `session_id`
4. **Input Processing:** Parse user message, selected tools/options, and filters from request body
5. **Query Planning:** Agent generates SQL queries scoped to `user_id`, `asset_master_id`, and `portfolio_id` filters (read-only)
6. **Data Retrieval:** Execute generated queries against PostgreSQL RDS via VPC peering (read-only connection)
7. **RAG Enrichment:** Query OpenSearch index via Bedrock Knowledge Bases for supplemental domain context
8. **Prompt Construction:** Combine retrieved data, RAG context, user history, and report-type-specific template
9. **AI Processing:** Bedrock API call with Claude Sonnet 4.5 + guardrails validation
10. **Response Validation:** Guardrails check - ensure response stays focused on the question, does not include general financial advice, and acknowledges information gaps
11. **PDF Generation:** Generate PDF from report data using provided template, store in S3, generate pre-signed download URL
12. **JSON Assembly:** Format response with report sections, conclusions, PDF download URL, UI button definitions, and popup configuration
13. **Session Update:** Store conversation turn in DynamoDB (message history per user)
14. **Audit Logging:** Log complete request/response cycle with timestamps in DynamoDB + prompt logging to S3

---

## 4. RAG Pipeline - OpenSearch & Bedrock Knowledge Bases

### 4.1 Architecture
```yaml
Knowledge Base Sources:
  - Financial domain documents (provided by GM Advisors)
  - Investment terminology and methodology references
  - Report template guidelines and formatting rules
  - Regulatory compliance context

Ingestion Pipeline:
  S3 (source documents) → Bedrock Knowledge Base → OpenSearch Serverless (vector index)

Query Flow:
  Agent query → Bedrock KB API → OpenSearch vector search → Ranked context chunks → Agent prompt enrichment
```

### 4.2 OpenSearch Configuration
```yaml
OpenSearch Serverless:
  Collection Type: VECTORSEARCH
  Encryption: AWS-managed keys
  Network: VPC access (revstar-access account)

Index Configuration:
  Engine: FAISS or NMSLIB
  Dimensions: Based on embedding model (Titan Embeddings)
  Similarity: Cosine similarity

Embedding Model: Amazon Titan Embeddings V2
```

### 4.3 Knowledge Base Integration
```yaml
Bedrock Knowledge Base:
  Data Source: S3 bucket with financial domain documents
  Chunking Strategy: Fixed-size with overlap (300 tokens, 50 overlap)
  Embedding Model: Amazon Titan Embeddings V2
  Vector Store: OpenSearch Serverless

Retrieval Configuration:
  Max Results: 5 relevant chunks per query
  Score Threshold: 0.7 minimum relevance
  Metadata Filtering: By document type, report category
```

---

## 5. Implementation Phases

### Phase 1: Infrastructure & Cross-Account Setup (Week 1-2)

#### 5.1 AWS Infrastructure (revstar-access Account)
```yaml
CDK Stack Deployment:
  - API Gateway with CORS (for GM Advisors chat UI origin)
  - Lambda Orchestrator (Python 3.12, 512 MB, 29s timeout)
  - DynamoDB tables (sessions, audit logs)
  - S3 buckets (generated PDFs, Knowledge Base sources, prompt logs)
  - CloudWatch log groups, metric filters, alarms
  - SNS alerting topic

AgentCore Runtime:
  - Configure ECS-based AgentCore Runtime
  - Deploy Strands Agent with initial tool set
  - Configure prompt versioning
```

#### 5.2 Cross-Account RDS Connectivity
```yaml
Networking:
  - VPC peering between revstar-access and gmadvisors accounts
    OR PrivateLink endpoint for RDS access
  - Security group rules allowing Lambda/AgentCore → RDS (port 5432)
  - Route table updates for cross-account traffic

IAM & Access:
  - Cross-account IAM role (revstar-rds-access) for read-only RDS access
  - RDS credentials stored in Secrets Manager (revstar-access account)
  - PostgreSQL read-only user with SELECT permissions on portfolio-manager schema

Validation:
  - Connectivity test from Lambda to gmadvisors RDS
  - Query latency baseline measurement
  - Confirm read-only enforcement at database level
```

#### 5.3 Bedrock AI & Guardrails Configuration
```yaml
Model Configuration:
  Primary Model: Claude Sonnet 4.5
  Temperature: 0.3 (consistency and reliability)
  Max Tokens: Configured per report type

Guardrails:
  - Financial data protection (no PII/account numbers in logs)
  - Response scope enforcement (focused on question, not general advice)
  - Confidence thresholds (trigger "I don't have enough information..." for uncertain answers)
  - Read-only enforcement validation (no INSERT/UPDATE/DELETE in generated SQL)
  - Content filtering for inappropriate financial recommendations

Prompt Versioning:
  - Portfolio Summary Report template v1
  - Portfolio Analytics Report template v1
  - System prompt with tool instructions and constraints
```

### Phase 2: Core Agent Development (Week 2-3)

#### 5.4 Agent Tool Development
```yaml
Database Query Tool:
  - Generates read-only SQL queries against portfolio-manager schema
  - Scoped by user_id, asset_master_id, portfolio_id
  - Query validation (reject non-SELECT statements)
  - Connection pooling for PostgreSQL
  - Timeout handling (query-level limits)

Report Generation Tool:
  - Report-type-specific prompt templates
  - JSON-to-PDF generation using provided template
  - PDF stored in S3 with pre-signed download URL
  - Section generation with data points, conclusions, warnings
  - UI button specification generation

Session Memory Tool:
  - Per-user conversation history (DynamoDB)
  - Session context loading and storage
  - User preference recall from user_settings_jsonb table
  - History-aware prompt construction

RAG Search Tool:
  - Bedrock Knowledge Base query integration
  - Context enrichment with domain-specific knowledge
  - Source attribution in report metadata

InvestLens Gateway Tools:
  - optimize_portfolio: Calls InvestLens Markowitz optimizer endpoint
  - performance_report: Calls InvestLens performance stats endpoint
  - factor_exposures: Calls InvestLens factor exposure endpoint
  - All tools pass user_id + shared API key (from Secrets Manager)
```

#### 5.5 Lambda Orchestrator Development
```yaml
Request Handling:
  - Input validation and sanitization
  - Rate limiting enforcement (5 requests per 5 seconds per user)
  - Session ID resolution and creation
  - AgentCore Runtime invocation

Response Handling:
  - JSON report formatting
  - UI action/button definitions
  - Popup configuration (auto-open by default)
  - Error response formatting

Rate Limiting Logic:
  - Track request timestamps per user_id in DynamoDB
  - Sliding window: 5 requests in 5-second window
  - Return 429 with message: "Report was recently generated. Please wait before requesting again."
```

#### 5.6 RAG Pipeline Setup
```yaml
OpenSearch Serverless:
  - Create vector search collection
  - Configure VPC access policies
  - Set up index with appropriate dimensions

Bedrock Knowledge Base:
  - Create S3 data source with financial domain documents
  - Configure chunking and embedding
  - Sync initial document set
  - Validate retrieval quality

Agent Integration:
  - Add RAG search as agent tool
  - Configure retrieval parameters
  - Test context enrichment quality
```

### Phase 3: Integration & Report Types (Week 3-4)

#### 5.7 Report Type 1: Portfolio Summary Report
```yaml
Data Sources:
  - portfolios table (portfolio definitions)
  - assets table (holdings)
  - asset_master table (reference data)
  - asset_data table (performance metrics)
  - user_settings_jsonb (user preferences)

Output Structure:
  - Portfolio overview section
  - Asset allocation breakdown
  - Performance highlights
  - Key conclusions and observations
  - Risk warnings (if applicable)

PDF Generation:
  - Report data mapped to provided PDF template
  - PDF generated and stored in S3 with pre-signed download URL
  - Formatting rules for numerical data
  - Chart/graph data points (if applicable)
```

#### 5.8 Report Type 2: Portfolio Analytics Report
```yaml
Data Sources:
  - asset_master + asset_data (asset analytics)
  - idea_assets (research suggestions)
  - portfolios (context)
  - RAG Knowledge Base (domain enrichment)

Output Structure:
  - Asset analysis section
  - Market context (from RAG)
  - Comparison with portfolio holdings
  - Recommendations with confidence levels
  - Caveats and disclaimers
```

#### 5.9 Chat UI Integration Points
```yaml
API Endpoints:
  POST /agent           - Send message / generate report
  GET  /agent/session   - Retrieve session history
  GET  /agent/health    - Health check

UI Button Specifications (delivered to GM Advisors team):
  - "Generate Portfolio Summary" button
  - "Generate Portfolio Analytics" button
  - "Explain" button (for selected text/options)
  - Report type selector (dropdown or toggle)
  - Asset/Portfolio filter controls

Popup Behavior:
  - By default, report opens in a popup
  - Popup displays the generated PDF report
  - PDF downloadable in the browser via pre-signed S3 URL
  - Close/minimize controls
  - Option to download or print

Chat Interaction Flow:
  1. User selects report type and filters
  2. User optionally selects specific tools/data sources
  3. User clicks "Explain" or sends chat message
  4. System shows "Generating your report, please wait..." (<30s target)
  5. Report popup opens with downloadable PDF
  6. User can ask follow-up questions in chat (session memory persists)
```

### Phase 4: Testing & Optimization (Week 4-5)

#### 5.10 Testing Strategy
```yaml
Functional Testing:
  - Each report type generates correct JSON output
  - Filters (asset_master_id, user_id, portfolio_id) scope data correctly
  - Session memory persists across conversation turns
  - Rate limiting blocks excessive requests
  - Guardrails trigger for out-of-scope questions

Integration Testing:
  - Cross-account RDS connectivity under load
  - RAG retrieval relevance and latency
  - End-to-end request flow (UI → API → Agent → RDS → Response)
  - API key + user_id flow validation
  - InvestLens internal endpoint connectivity and shared secret validation

Performance Testing:
  - Target: <30 seconds end-to-end response time
  - Query optimization against 18-table schema
  - RAG retrieval latency benchmarking
  - Concurrent user simulation

User Acceptance Testing:
  - Demo for Grand Management Advisors team
  - Report output validation against expectations
  - PDF template mapping verification
  - Feedback incorporation
```

#### 5.11 Latency Optimization
```yaml
Target: <30 seconds end-to-end

Strategies:
  - Connection pooling for PostgreSQL (avoid cold connections)
  - Query result caching in DynamoDB (TTL-based)
  - Streaming responses where possible
  - Pre-computed aggregations for common queries
  - RAG index optimization (chunk size, retrieval count)
  - Lambda provisioned concurrency (reduce cold starts)

User Experience:
  - Immediate "Please wait, generating your report..." feedback
  - Progress indicators if streaming is enabled
  - Graceful timeout handling with partial results if possible
```

### Phase 5: Documentation & Handoff (Week 5)

#### 5.12 Documentation
```yaml
Technical Docs:
  - API specification (OpenAPI/Swagger)
  - Integration guide for GM Advisors frontend team
  - Deployment guide (CDK + AgentCore)
```

#### 5.13 Handoff
```yaml
Deliverables:
  - JSON API contract documentation
  - UI button specification document
  - PDF template design mapping document
  - List of predefined questions and expected conclusions
```

---

## 6. Guardrails & Error Handling

### 6.1 Bedrock Guardrails Configuration
```yaml
Content Policies:
  - No general financial advice (response must be data-driven from user's portfolio)
  - No speculative or uncertain statements without explicit disclaimers
  - No data from other users or accounts (strict user_id scoping)
  - No raw SQL or internal system details in responses

Confidence Handling:
  - If data is insufficient: "I don't have enough information to answer this question based on your current portfolio data."
  - If question is out of scope: "This question falls outside the scope of your portfolio analysis. I can help with [available report types]."
  - If RAG context is low-confidence: Omit or caveat the supplemental information

SQL Safety:
  - Only SELECT statements allowed (validated before execution)
  - Parameterized queries to prevent SQL injection
  - Query timeout limits (10 seconds per query)
  - Row limit enforcement (prevent full table scans returning excessive data)
```

### 6.2 Graceful Error Responses
```yaml
Error Categories:
  400 - Bad Request:
    "Please provide a valid report type and at least one filter (portfolio or asset)."

  401/403 - Unauthorized:
    "Your session has expired. Please log in again."

  404 - No Data Found:
    "No portfolio data found matching your criteria. Please verify your asset or portfolio selection."

  408 - Timeout:
    "The report is taking longer than expected. Please try again with a more specific query."

  429 - Rate Limited:
    "Report was recently generated. Please wait a moment before requesting again."

  500 - Internal Error:
    "We encountered an issue generating your report. Our team has been notified. Please try again shortly."

  503 - Service Unavailable:
    "The reporting service is temporarily unavailable. Please try again in a few minutes."
```

---

## 7. Technical Specifications

### 7.1 Authentication & Security
- **Authentication:** API Gateway API key (client → agent); shared API key in Secrets Manager (agent → InvestLens internal endpoints). User identity (`user_id`) passed explicitly from InvestLens session at invocation time.
- **Authorization:** User-scoped data access (user_id filtering on all queries)
- **Database Security:** Read-only PostgreSQL user, parameterized queries, no DDL/DML
- **Network Security:** VPC peering with security group restrictions, TLS encryption in transit
- **Secrets Management:** RDS credentials, API keys stored in Secrets Manager
- **Audit Logging:** Complete request/response audit trails in DynamoDB + S3

### 7.2 AI/ML Specifications
- **Model:** Claude Sonnet 4.5 (anthropic.claude-sonnet-4-5-20250929-v1:0)
- **Temperature:** 0.3 for consistent, reliable report output
- **Guardrails:** Financial data protection, scope enforcement, confidence thresholds
- **RAG:** Bedrock Knowledge Bases with OpenSearch Serverless vector store
- **Embeddings:** Amazon Titan Embeddings V2
- **Prompt Versioning:** Managed templates per report type with version tracking

### 7.3 Infrastructure
- **Lambda:** Python 3.12, 512 MB memory, 29s timeout
- **AgentCore Runtime:** ECS-based, managed by Bedrock AgentCore service
- **DynamoDB:** On-demand capacity for sessions and audit logs
- **OpenSearch Serverless:** Vector search collection, VPC access
- **S3:** Versioning enabled, encryption at rest, lifecycle policies

---

## 8. Deliverables

### 8.1 Code & Infrastructure
- AWS CDK stack deployed in revstar-access account (API Gateway, Lambda, DynamoDB, S3, OpenSearch, CloudWatch)
- Bedrock AgentCore agent with database query, RAG search, report generation, and session memory tools
- Bedrock Knowledge Base with OpenSearch Serverless vector store
- Cross-account VPC peering/PrivateLink configuration for RDS access
- Bedrock guardrails configuration for financial reporting constraints

### 8.2 Integration Artifacts
- JSON API contract documentation (OpenAPI/Swagger)
- UI button specification document (button IDs, labels, actions for GM Advisors frontend team)
- PDF template design mapping (JSON fields → PDF template sections)
- List of predefined questions and expected conclusions per report type

### 8.3 Documentation
- API specification and integration guide
- Deployment guide (CDK + AgentCore + RAG pipeline)

---

## 9. Timeline & Milestones

| Week | Phase | Milestone | Deliverables |
|------|-------|-----------|--------------|
| 1 | Infrastructure | AWS Setup & Cross-Account Connectivity | CDK deployed, VPC peering established, RDS connectivity confirmed |
| 2 | Infrastructure + Dev | AgentCore + RAG Pipeline Setup | AgentCore runtime deployed, OpenSearch collection created, Knowledge Base configured |
| 3 | Core Development | Agent Tools & Report Type 1 | DB query tool, session memory, Portfolio Summary report working end-to-end |
| 4 | Integration + Report Type 2 | Full Integration & Second Report | Portfolio Analytics report, UI button specs delivered, rate limiting active |
| 5 | Testing + Handoff | UAT & Documentation | Performance validated (<30s), documentation complete, knowledge transfer session |

---
