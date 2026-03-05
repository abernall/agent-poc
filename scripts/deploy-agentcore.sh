#!/bin/bash

# GMA Investment Agent - Deployment Script
# Deploys CDK infrastructure + AgentCore agent and wires them together.

set -e

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

CLIENT_NAME=""
AWS_REGION="us-east-1"
ENVIRONMENT="production"
AWS_PROFILE=""
DRY_RUN=false

print_status()  { echo -e "${BLUE}[INFO]${NC} $1"; }
print_success() { echo -e "${GREEN}[SUCCESS]${NC} $1"; }
print_warning() { echo -e "${YELLOW}[WARNING]${NC} $1"; }
print_error()   { echo -e "${RED}[ERROR]${NC} $1"; }

show_help() {
    cat << EOF
GMA Investment Agent - Deployment Script

Usage: ./deploy-agentcore.sh [OPTIONS]

OPTIONS:
    -c, --client-name NAME     Client name (required)
    -r, --region REGION        AWS region (default: us-east-1)
    -e, --environment ENV      Environment (default: production)
    -p, --aws-profile PROFILE  AWS profile to use (required)
    -d, --dry-run              Validate configuration without deploying
    -h, --help                 Show this help message

Examples:
    ./deploy-agentcore.sh -c "gma" -p "gma-ia"
    ./deploy-agentcore.sh -c "gma" -r "us-west-2" -e "staging" -p "gma-ia"
    ./deploy-agentcore.sh -c "gma" -p "gma-ia" --dry-run

EOF
}

# Parse command line arguments
while [[ $# -gt 0 ]]; do
    case $1 in
        -c|--client-name)   CLIENT_NAME="$2"; shift 2 ;;
        -r|--region)        AWS_REGION="$2"; shift 2 ;;
        -e|--environment)   ENVIRONMENT="$2"; shift 2 ;;
        -p|--aws-profile)   AWS_PROFILE="$2"; shift 2 ;;
        -d|--dry-run)       DRY_RUN=true; shift ;;
        -h|--help)          show_help; exit 0 ;;
        *) print_error "Unknown option: $1"; show_help; exit 1 ;;
    esac
done

if [[ -z "$CLIENT_NAME" ]]; then
    print_error "Client name is required. Use -c or --client-name"
    exit 1
fi

if [[ -z "$AWS_PROFILE" ]]; then
    print_error "AWS profile is required. Use -p or --aws-profile"
    exit 1
fi

CLIENT_NAME_CLEAN=$(echo "$CLIENT_NAME" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9-]/-/g' | sed 's/--*/-/g' | sed 's/^-\|-$//g')

print_status "Starting deployment for client: $CLIENT_NAME"
print_status "Configuration:"
echo "  - Client Name: $CLIENT_NAME"
echo "  - Sanitized Name: $CLIENT_NAME_CLEAN"
echo "  - AWS Region: $AWS_REGION"
echo "  - Environment: $ENVIRONMENT"
echo "  - AWS Profile: $AWS_PROFILE"
echo "  - Dry Run: $DRY_RUN"

# -----------------------------------------------------------------------
# Pre-deployment checks
# -----------------------------------------------------------------------
print_status "Running pre-deployment checks..."

if ! command -v aws &> /dev/null; then
    print_error "AWS CLI is not installed."
    exit 1
fi

if ! aws sts get-caller-identity --profile "$AWS_PROFILE" &> /dev/null; then
    print_error "AWS credentials not configured for profile '$AWS_PROFILE'."
    exit 1
fi

if ! command -v npx &> /dev/null; then
    print_error "Node.js/npm is not installed."
    exit 1
fi

if ! command -v agentcore &> /dev/null; then
    print_error "AgentCore CLI is not installed. Install with: pip install bedrock-agentcore"
    exit 1
fi

if [[ ! -f "infra/package.json" ]]; then
    print_error "This script must be run from the project root directory."
    exit 1
fi

if [[ ! -f "agentcore_agents/app.py" ]]; then
    print_error "Agent entrypoint 'agentcore_agents/app.py' not found."
    exit 1
fi

if [[ ! -f "functions/agentcore-integration/index.py" ]]; then
    print_error "Lambda function 'functions/agentcore-integration/index.py' not found."
    exit 1
fi

print_success "Pre-deployment checks passed"

# -----------------------------------------------------------------------
# Bedrock model access check
# -----------------------------------------------------------------------
print_status "Checking Bedrock model access..."
BEDROCK_MODELS=$(aws bedrock list-foundation-models --region "$AWS_REGION" --profile "$AWS_PROFILE" 2>/dev/null | jq -r '.modelSummaries[].modelId' | head -5)
if [[ -z "$BEDROCK_MODELS" ]]; then
    print_warning "Unable to list Bedrock models. Ensure Bedrock is enabled in region $AWS_REGION"
else
    print_success "Bedrock access verified."
fi

# -----------------------------------------------------------------------
# Client-specific branch
# -----------------------------------------------------------------------
print_status "Creating client-specific Git branch..."
BRANCH_NAME="client-$CLIENT_NAME_CLEAN"

if git show-ref --verify --quiet "refs/heads/$BRANCH_NAME"; then
    print_warning "Branch $BRANCH_NAME already exists. Switching to it."
    git checkout "$BRANCH_NAME"
else
    git checkout -b "$BRANCH_NAME"
    print_success "Created new branch: $BRANCH_NAME"
fi

# -----------------------------------------------------------------------
# Outputs directory
# -----------------------------------------------------------------------
OUTPUTS_DIR="client-deployments/$CLIENT_NAME_CLEAN"
mkdir -p "$OUTPUTS_DIR"

if [[ "$DRY_RUN" == "true" ]]; then
    print_warning "DRY RUN MODE - No actual deployment will occur"
    print_status "Validating CDK synthesis..."
    cd infra
    npm install
    npx cdk synth > "../$OUTPUTS_DIR/cloudformation-template.yaml"
    print_success "CDK synthesis successful. Template saved to $OUTPUTS_DIR/cloudformation-template.yaml"
    exit 0
fi

# -----------------------------------------------------------------------
# Deploy CDK infrastructure
# -----------------------------------------------------------------------
print_status "Installing Node.js dependencies..."
cd infra
npm install

print_status "Deploying AWS infrastructure..."
print_warning "This may take 10-15 minutes..."

DEPLOYMENT_LOG="../$OUTPUTS_DIR/deployment-$(date +%Y%m%d-%H%M%S).log"

npx cdk deploy \
    --outputs-file "../$OUTPUTS_DIR/cdk-outputs.json" \
    --require-approval never \
    --profile "$AWS_PROFILE" \
    2>&1 | tee "$DEPLOYMENT_LOG"

if [[ ${PIPESTATUS[0]} -ne 0 ]]; then
    print_error "CDK deployment failed. Check the log: $DEPLOYMENT_LOG"
    exit 1
fi

print_success "Infrastructure deployment completed!"

# -----------------------------------------------------------------------
# Extract CDK outputs
# -----------------------------------------------------------------------
STACK_NAME="GmaInvestmentAgentStack"

if [[ -f "../$OUTPUTS_DIR/cdk-outputs.json" ]]; then
    API_URL=$(jq -r ".[\"$STACK_NAME\"].ApiUrl // empty" "../$OUTPUTS_DIR/cdk-outputs.json")
    API_KEY_ID=$(jq -r ".[\"$STACK_NAME\"].ApiKeyId // empty" "../$OUTPUTS_DIR/cdk-outputs.json")
    BUCKET_NAME=$(jq -r ".[\"$STACK_NAME\"].AgentBucketName // empty" "../$OUTPUTS_DIR/cdk-outputs.json")
    SESSIONS_TABLE=$(jq -r ".[\"$STACK_NAME\"].SessionsTableName // empty" "../$OUTPUTS_DIR/cdk-outputs.json")
    AUDIT_TABLE=$(jq -r ".[\"$STACK_NAME\"].AuditTableName // empty" "../$OUTPUTS_DIR/cdk-outputs.json")

    print_status "Deployment outputs:"
    echo "  - API Gateway URL: $API_URL"
    echo "  - API Key ID: $API_KEY_ID"
    echo "  - S3 Bucket: $BUCKET_NAME"
    echo "  - Sessions Table: $SESSIONS_TABLE"
    echo "  - Audit Table: $AUDIT_TABLE"
fi

if [[ -z "$API_URL" ]]; then
    print_error "Failed to get API Gateway URL from CDK outputs"
    exit 1
fi

# Retrieve the actual API key value
if [[ -n "$API_KEY_ID" ]]; then
    API_KEY_VALUE=$(aws apigateway get-api-key --api-key "$API_KEY_ID" --include-value --profile "$AWS_PROFILE" --region "$AWS_REGION" 2>/dev/null | jq -r '.value // empty')
    if [[ -n "$API_KEY_VALUE" ]]; then
        print_success "API key retrieved successfully"
    else
        print_warning "Could not retrieve API key value"
    fi
fi

# -----------------------------------------------------------------------
# Deploy AgentCore agent
# -----------------------------------------------------------------------
print_status "Deploying AgentCore agent..."
cd ..
cd agentcore_agents

AGENT_NAME="gma_investment_agent"
print_status "Checking for existing agent configuration..."

if [[ -f ".bedrock_agentcore.yaml" ]] && grep -q "$AGENT_NAME" ".bedrock_agentcore.yaml"; then
    print_status "Found existing agent: $AGENT_NAME"
    AGENT_STATUS=$(agentcore status 2>/dev/null)
    AGENT_ARN=$(echo "$AGENT_STATUS" | grep -o 'arn:aws:bedrock-agentcore:[^[:space:]]*' | head -1)

    if [[ -n "$AGENT_ARN" ]]; then
        print_success "Using existing agent: $AGENT_ARN"
    else
        print_warning "Agent exists but ARN not found, launching..."
        LAUNCH_RESULT=$(agentcore launch)
        AGENT_ARN=$(echo "$LAUNCH_RESULT" | grep -o 'arn:aws:bedrock-agentcore:[^[:space:]]*' | head -1)
    fi
else
    print_status "Creating new agent: $AGENT_NAME"
    agentcore configure \
        --entrypoint app.py \
        --name "$AGENT_NAME" \
        --region "$AWS_REGION"

    print_status "Launching agent..."
    LAUNCH_RESULT=$(agentcore launch)
    AGENT_ARN=$(echo "$LAUNCH_RESULT" | grep -o 'arn:aws:bedrock-agentcore:[^[:space:]]*' | head -1)
fi

if [[ -z "$AGENT_ARN" ]]; then
    print_error "Failed to get agent ARN"
    exit 1
fi

print_success "Agent ready: $AGENT_ARN"

# -----------------------------------------------------------------------
# Update Lambda environment variables
# -----------------------------------------------------------------------
print_status "Updating Lambda environment with AgentCore Runtime ARN..."
aws lambda update-function-configuration \
    --function-name "gma-agent-integration" \
    --environment "Variables={AGENTCORE_RUNTIME_ARN=$AGENT_ARN,REGION=$AWS_REGION,RDS_SECRET_ARN=agentcore/rds-credentials,SESSIONS_TABLE=$SESSIONS_TABLE,AUDIT_TABLE=$AUDIT_TABLE,S3_BUCKET=$BUCKET_NAME}" \
    --profile "$AWS_PROFILE" \
    --region "$AWS_REGION" > /dev/null

if [[ $? -eq 0 ]]; then
    print_success "Lambda environment updated"
else
    print_warning "Failed to update Lambda environment. You may need to update it manually."
fi

cd ..

# -----------------------------------------------------------------------
# Save deployment info
# -----------------------------------------------------------------------
cat > "$OUTPUTS_DIR/deployment-info.json" << DEPL
{
  "client_name": "$CLIENT_NAME",
  "aws_profile": "$AWS_PROFILE",
  "region": "$AWS_REGION",
  "environment": "$ENVIRONMENT",
  "stack_name": "$STACK_NAME",
  "agent_name": "$AGENT_NAME",
  "agent_arn": "$AGENT_ARN",
  "api_url": "$API_URL",
  "api_key_id": "$API_KEY_ID",
  "s3_bucket": "$BUCKET_NAME",
  "sessions_table": "$SESSIONS_TABLE",
  "audit_table": "$AUDIT_TABLE",
  "deployment_time": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
DEPL

# -----------------------------------------------------------------------
# Client handoff documentation
# -----------------------------------------------------------------------
print_status "Generating client documentation..."

cat > "$OUTPUTS_DIR/client-handoff-summary.md" << EOF
# $CLIENT_NAME - GMA Investment Agent Deployment Summary

## Deployment Information
- **Client Name**: $CLIENT_NAME
- **Deployment Date**: $(date)
- **AWS Region**: $AWS_REGION
- **Environment**: $ENVIRONMENT
- **Stack**: $STACK_NAME

## Resources Created
- **API Gateway URL**: $API_URL
- **API Key ID**: $API_KEY_ID
- **S3 Bucket**: $BUCKET_NAME
- **Sessions Table**: $SESSIONS_TABLE (DynamoDB, TTL 30 days)
- **Audit Table**: $AUDIT_TABLE (DynamoDB, TTL 90 days)
- **AgentCore Agent ARN**: $AGENT_ARN

## Authentication
This API uses **API key authentication** via the \`x-api-key\` header.
User identification is passed in the request body as \`user_id\` (integer).

### Health Check
\`\`\`bash
curl ${API_URL}
\`\`\`

### Query the Agent
\`\`\`bash
curl -X POST ${API_URL}agent \\
  -H "Content-Type: application/json" \\
  -H "x-api-key: YOUR_API_KEY" \\
  -d '{
    "user_id": 19,
    "prompt": "Show me my portfolios",
    "session_id": "test-001"
  }'
\`\`\`

### Frontend Integration Example
\`\`\`javascript
const API_URL = '${API_URL}';

async function queryAgent(apiKey, userId, prompt, sessionId) {
  const response = await fetch(\`\${API_URL}agent\`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-api-key': apiKey,
    },
    body: JSON.stringify({
      user_id: userId,
      prompt: prompt,
      session_id: sessionId,
    }),
  });
  return response.json();
}
\`\`\`

## Agent Capabilities
- Query investment portfolios, assets, and price history
- User-scoped data access (each user sees only their own portfolios)
- Conversation history persisted in DynamoDB (30-day retention)
- Audit logging of all requests (90-day retention)
- Read-only database access with query validation

## Next Steps
1. Distribute the API key to authorised consumers
2. Test with a valid user_id from the users table
3. Set up monitoring via CloudWatch
4. Configure alerting as needed

## Support
- **Deployment Log**: See deployment-*.log
- **CDK Outputs**: cdk-outputs.json
EOF

# -----------------------------------------------------------------------
# Test the deployment
# -----------------------------------------------------------------------
print_status "Testing deployment..."
TEST_RESPONSE=$(curl -s "${API_URL}")

if echo "$TEST_RESPONSE" | grep -q "GMA Investment Agent API is running"; then
    print_success "Health check passed"
else
    print_warning "Health check returned unexpected response: $TEST_RESPONSE"
fi

# -----------------------------------------------------------------------
# Monitoring script
# -----------------------------------------------------------------------
cat > "$OUTPUTS_DIR/monitor-deployment.sh" << 'MONITOR'
#!/bin/bash
echo "=== GMA Investment Agent Health Check ==="
echo "Date: $(date)"
echo ""

if [[ -n "$API_URL" ]]; then
    echo "Testing API Gateway..."
    HTTP_STATUS=$(curl -s -o /dev/null -w "%{http_code}" "$API_URL")
    if [[ "$HTTP_STATUS" == "200" || "$HTTP_STATUS" == "403" ]]; then
        echo "  API Gateway: HEALTHY (HTTP $HTTP_STATUS)"
    else
        echo "  API Gateway: HTTP $HTTP_STATUS"
    fi
fi

if [[ -n "$SESSIONS_TABLE" ]]; then
    echo "Checking Sessions Table..."
    aws dynamodb describe-table --table-name "$SESSIONS_TABLE" > /dev/null 2>&1 && echo "  Sessions Table: HEALTHY" || echo "  Sessions Table: UNHEALTHY"
fi

if [[ -n "$AUDIT_TABLE" ]]; then
    echo "Checking Audit Table..."
    aws dynamodb describe-table --table-name "$AUDIT_TABLE" > /dev/null 2>&1 && echo "  Audit Table: HEALTHY" || echo "  Audit Table: UNHEALTHY"
fi

if [[ -n "$BUCKET_NAME" ]]; then
    echo "Checking S3 bucket..."
    aws s3 ls "s3://$BUCKET_NAME" > /dev/null 2>&1 && echo "  S3 Bucket: HEALTHY" || echo "  S3 Bucket: UNHEALTHY"
fi

echo ""
echo "CloudWatch: https://console.aws.amazon.com/cloudwatch/"
MONITOR

chmod +x "$OUTPUTS_DIR/monitor-deployment.sh"

# -----------------------------------------------------------------------
# Done
# -----------------------------------------------------------------------
print_success "Deployment completed successfully!"
print_status "Client handoff documentation created in: $OUTPUTS_DIR/"
print_status "Files generated:"
echo "  - client-handoff-summary.md"
echo "  - deployment-info.json"
echo "  - cdk-outputs.json"
echo "  - monitor-deployment.sh"

print_status "Next steps:"
echo "1. Review the client handoff documentation"
echo "2. Test the agent with a valid user_id"
echo "3. Distribute the API key"
echo "4. Set up monitoring and alerting"

print_success "Ready for client handoff!"
