import {
  Stack,
  StackProps,
  Duration,
  CfnOutput,
  RemovalPolicy,
  Tags,
  AssetHashType,
} from "aws-cdk-lib";
import { Construct } from "constructs";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as lambda from "aws-cdk-lib/aws-lambda";
import * as apigw from "aws-cdk-lib/aws-apigateway";
import * as iam from "aws-cdk-lib/aws-iam";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import { join } from "path";

// gmadvisors account where the RDS lives
const PEER_ACCOUNT_ID = "425547997978";
const PEER_VPC_ID = "vpc-0f5ed8bd3ead934fc";
const PEER_VPC_CIDR = "172.31.0.0/16"; // default VPC CIDR
// Created manually (cross-account peering needs acceptance by gmadvisors)
const PEERING_CONNECTION_ID = "pcx-00cf01ada423a4855";

export class GmaInvestmentAgentStack extends Stack {
  constructor(scope: Construct, id: string, props?: StackProps) {
    super(scope, id, props);

    Tags.of(this).add("Project", "GMA-Investment-Agent");
    Tags.of(this).add("ManagedBy", "CDK");
    Tags.of(this).add("Environment", "production");

    // ── VPC for Lambda (cross-account RDS access) ────────────────
    const vpc = new ec2.Vpc(this, "AgentVpc", {
      vpcName: "gma-agent-vpc",
      ipAddresses: ec2.IpAddresses.cidr("10.0.0.0/16"),
      maxAzs: 2,
      natGateways: 1,
      subnetConfiguration: [
        {
          name: "Public",
          subnetType: ec2.SubnetType.PUBLIC,
          cidrMask: 24,
        },
        {
          name: "Private",
          subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS,
          cidrMask: 24,
        },
      ],
    });

    // Security group for Lambda — allows outbound to RDS (5432) and HTTPS (443)
    const lambdaSg = new ec2.SecurityGroup(this, "LambdaSg", {
      vpc,
      securityGroupName: "gma-agent-lambda-sg",
      description: "Security group for GMA Agent Lambda",
      allowAllOutbound: true,
    });

    // ── VPC Peering to gmadvisors account ──────────────────────────
    // Peering was created manually (cross-account requires acceptance by peer).
    // Eugene must accept pcx-00cf01ada423a4855 in the gmadvisors console.
    // Routes below will only work once the peering is in "active" state.
    vpc.privateSubnets.forEach((subnet, index) => {
      new ec2.CfnRoute(this, `PeerRoute${index}`, {
        routeTableId: subnet.routeTable.routeTableId,
        destinationCidrBlock: PEER_VPC_CIDR,
        vpcPeeringConnectionId: PEERING_CONNECTION_ID,
      });
    });

    // ── S3 Bucket ──────────────────────────────────────────────
    const bucket = new s3.Bucket(this, "AgentBucket", {
      bucketName: `gma-investment-agent-${this.account}-${this.region}`,
      versioned: true,
      encryption: s3.BucketEncryption.S3_MANAGED,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      removalPolicy: RemovalPolicy.DESTROY,
      lifecycleRules: [
        {
          id: "DeleteOldVersions",
          enabled: true,
          noncurrentVersionExpiration: Duration.days(30),
        },
        {
          id: "DeleteIncompleteMultipartUploads",
          enabled: true,
          abortIncompleteMultipartUploadAfter: Duration.days(7),
        },
      ],
    });

    // ── DynamoDB Tables ────────────────────────────────────────
    const sessionsTable = new dynamodb.Table(this, "SessionsTable", {
      tableName: "gma-agent-sessions",
      partitionKey: { name: "session_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: RemovalPolicy.DESTROY,
      timeToLiveAttribute: "ttl",
    });
    sessionsTable.addGlobalSecondaryIndex({
      indexName: "user_id-timestamp-index",
      partitionKey: { name: "user_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.STRING },
    });

    const auditTable = new dynamodb.Table(this, "AuditLogsTable", {
      tableName: "gma-agent-audit-logs",
      partitionKey: { name: "request_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      removalPolicy: RemovalPolicy.DESTROY,
      timeToLiveAttribute: "ttl",
    });
    auditTable.addGlobalSecondaryIndex({
      indexName: "user_id-timestamp-index",
      partitionKey: { name: "user_id", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "timestamp", type: dynamodb.AttributeType.STRING },
    });

    // ── Secrets Manager (reference existing RDS credentials) ───
    const rdsCredentialsSecret = secretsmanager.Secret.fromSecretNameV2(
      this,
      "RdsCredentialsSecret",
      "agentcore/rds-credentials"
    );

    // ── API Gateway ────────────────────────────────────────────
    const api = new apigw.RestApi(this, "AgentApi", {
      restApiName: "gma-investment-agent-api",
      description: "GMA Investment Agent API",
      defaultCorsPreflightOptions: {
        allowOrigins: apigw.Cors.ALL_ORIGINS,
        allowMethods: apigw.Cors.ALL_METHODS,
        allowHeaders: ["Content-Type", "X-Api-Key", "X-Session-ID", "X-User-ID"],
      },
      deployOptions: {
        stageName: "prod",
        tracingEnabled: true,
      },
    });

    // Health check (no auth)
    api.root.addMethod(
      "GET",
      new apigw.MockIntegration({
        integrationResponses: [{
          statusCode: "200",
          responseTemplates: {
            "application/json": JSON.stringify({
              message: "GMA Investment Agent API is running",
              status: "healthy",
            }),
          },
        }],
        requestTemplates: {
          "application/json": JSON.stringify({ statusCode: 200 }),
        },
      }),
      {
        methodResponses: [{ statusCode: "200" }],
        authorizationType: apigw.AuthorizationType.NONE,
      }
    );

    // ── IAM Role for Lambda ────────────────────────────────────
    const lambdaRole = new iam.Role(this, "LambdaExecutionRole", {
      assumedBy: new iam.ServicePrincipal("lambda.amazonaws.com"),
      managedPolicies: [
        iam.ManagedPolicy.fromAwsManagedPolicyName("service-role/AWSLambdaBasicExecutionRole"),
        iam.ManagedPolicy.fromAwsManagedPolicyName("service-role/AWSLambdaVPCAccessExecutionRole"),
      ],
      inlinePolicies: {
        AgentCorePolicy: new iam.PolicyDocument({
          statements: [
            new iam.PolicyStatement({
              effect: iam.Effect.ALLOW,
              actions: ["bedrock-agentcore:InvokeAgentRuntime"],
              resources: ["*"],
            }),
            new iam.PolicyStatement({
              effect: iam.Effect.ALLOW,
              actions: [
                "bedrock:InvokeModel",
                "bedrock:InvokeModelWithResponseStream",
              ],
              resources: ["arn:aws:bedrock:*::foundation-model/*"],
            }),
            new iam.PolicyStatement({
              effect: iam.Effect.ALLOW,
              actions: ["secretsmanager:GetSecretValue"],
              resources: [
                `arn:aws:secretsmanager:${this.region}:${this.account}:secret:agentcore/*`,
              ],
            }),
            new iam.PolicyStatement({
              effect: iam.Effect.ALLOW,
              actions: [
                "xray:PutTraceSegments",
                "xray:PutTelemetryRecords",
              ],
              resources: ["*"],
            }),
          ],
        }),
      },
    });

    // ── Lambda Function (in VPC for RDS access) ──────────────────
    const agentLambda = new lambda.Function(this, "AgentIntegrationLambda", {
      functionName: "gma-agent-integration",
      runtime: lambda.Runtime.PYTHON_3_12,
      handler: "index.lambda_handler",
      code: lambda.Code.fromAsset(join(__dirname, "../../functions/agentcore-integration"), {
        assetHashType: AssetHashType.OUTPUT,
        bundling: {
          image: lambda.Runtime.PYTHON_3_12.bundlingImage,
          platform: "linux/amd64",
          command: [
            "bash", "-c",
            "pip install -r requirements.txt -t /asset-output && cp -au . /asset-output",
          ],
        },
      }),
      role: lambdaRole,
      timeout: Duration.seconds(29),
      memorySize: 512,
      vpc,
      vpcSubnets: { subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS },
      securityGroups: [lambdaSg],
      environment: {
        AGENTCORE_RUNTIME_ARN: process.env.AGENTCORE_RUNTIME_ARN || "TBD",
        REGION: this.region,
        SESSIONS_TABLE: sessionsTable.tableName,
        AUDIT_TABLE: auditTable.tableName,
        RDS_SECRET_ARN: rdsCredentialsSecret.secretArn,
        S3_BUCKET: bucket.bucketName,
      },
      tracing: lambda.Tracing.ACTIVE,
    });

    // Grant Lambda access to resources
    sessionsTable.grantReadWriteData(agentLambda);
    auditTable.grantReadWriteData(agentLambda);
    rdsCredentialsSecret.grantRead(agentLambda);
    bucket.grantReadWrite(agentLambda);

    // Grant AgentCore runtime role access to the RDS secret
    const agentCoreRuntimeRole = iam.Role.fromRoleName(
      this,
      "AgentCoreRuntimeRole",
      "AmazonBedrockAgentCoreSDKRuntime-us-east-1-5f181dd858"
    );
    rdsCredentialsSecret.grantRead(agentCoreRuntimeRole);

    // ── API Key + Usage Plan ───────────────────────────────────
    const apiKey = api.addApiKey("GmaApiKey", {
      apiKeyName: "gma-investment-agent-api-key",
      description: "API key for GMA Investment Agent",
    });

    const usagePlan = api.addUsagePlan("GmaUsagePlan", {
      name: "gma-investment-agent-usage-plan",
      description: "Usage plan for GMA Investment Agent",
      apiStages: [{ api, stage: api.deploymentStage }],
      throttle: {
        rateLimit: 50,
        burstLimit: 100,
      },
    });
    usagePlan.addApiKey(apiKey);

    // POST /agent (API key required)
    const agentResource = api.root.addResource("agent");
    agentResource.addMethod(
      "POST",
      new apigw.LambdaIntegration(agentLambda),
      {
        apiKeyRequired: true,
        authorizationType: apigw.AuthorizationType.NONE,
      }
    );

    // ── Outputs ────────────────────────────────────────────────
    new CfnOutput(this, "ApiUrl", {
      value: api.url,
      description: "API Gateway URL",
    });

    new CfnOutput(this, "BucketName", {
      value: bucket.bucketName,
      description: "S3 bucket for agent artifacts",
    });

    new CfnOutput(this, "SessionsTableName", {
      value: sessionsTable.tableName,
      description: "DynamoDB sessions table",
    });

    new CfnOutput(this, "AuditTableName", {
      value: auditTable.tableName,
      description: "DynamoDB audit logs table",
    });

    new CfnOutput(this, "ApiKeyId", {
      value: apiKey.keyId,
      description: "API Gateway API Key ID",
    });

    new CfnOutput(this, "LambdaArn", {
      value: agentLambda.functionArn,
      description: "Lambda function ARN",
    });

    new CfnOutput(this, "VpcId", {
      value: vpc.vpcId,
      description: "VPC ID for the agent",
    });

    new CfnOutput(this, "VpcPeeringConnectionId", {
      value: PEERING_CONNECTION_ID,
      description: "VPC Peering Connection ID — Eugene must accept this in gmadvisors account",
    });
  }
}
