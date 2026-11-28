import { CfnOutput, CfnParameter, Duration, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as kms from "aws-cdk-lib/aws-kms";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";

export class AiClaimQueueStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account) || this.region !== "ap-southeast-2") {
      throw new Error("AI Claim Check requires dev and an explicit regional account");
    }
    const visibility = new CfnParameter(this, "VisibilityTimeoutSeconds", {
      type: "Number",
      minValue: 1,
      maxValue: 43200,
      description: "Reviewed SQS lease for the AI worker and its provider timeout",
    });
    const key = new kms.Key(this, "EnvelopeKey", {
      description: "Wrap short-lived AI Claim Check data keys",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const pseudonymKey = new kms.Key(this, "PseudonymKey", {
      description: "Dedicated HMAC key for monthly AI Claim Check tenant pseudonyms",
      keySpec: kms.KeySpec.HMAC_256,
      keyUsage: kms.KeyUsage.GENERATE_VERIFY_MAC,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const claims = new dynamodb.Table(this, "Claims", {
      tableName: "foodtech-ai-claims-dev",
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: false },
      timeToLiveAttribute: "expires_at",
      removalPolicy: RemovalPolicy.RETAIN,
    });
    claims.addGlobalSecondaryIndex({
      indexName: "claim-expiry",
      partitionKey: { name: "expiry_bucket", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "expires_at", type: dynamodb.AttributeType.NUMBER },
      projectionType: dynamodb.ProjectionType.INCLUDE,
      nonKeyAttributes: ["attempt_id", "tenant_pseudonym"],
    });
    const queueName = "foodtech-ai-claims-dev";
    const dlq = new sqs.Queue(this, "DeadLetterQueue", {
      queueName: "foodtech-ai-claims-dlq-dev",
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: Duration.days(4),
    });
    (dlq.node.defaultChild as sqs.CfnQueue).redriveAllowPolicy = {
      redrivePermission: "byQueue",
      sourceQueueArns: [this.formatArn({ service: "sqs", resource: queueName })],
    };
    const queue = new sqs.Queue(this, "Queue", {
      queueName,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      retentionPeriod: Duration.days(1),
      visibilityTimeout: Duration.seconds(visibility.valueAsNumber),
      deadLetterQueue: { queue: dlq, maxReceiveCount: 3 },
    });
    this.templateOptions.description = "Encrypted short-lived AI Claim Check storage and metadata-only SQS transport";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    new CfnOutput(this, "ClaimTableName", { value: claims.tableName });
    new CfnOutput(this, "ClaimQueueUrl", { value: queue.queueUrl });
    new CfnOutput(this, "ClaimDeadLetterQueueUrl", { value: dlq.queueUrl });
    new CfnOutput(this, "ClaimEnvelopeKeyArn", { value: key.keyArn });
    new CfnOutput(this, "ClaimPseudonymKeyArn", { value: pseudonymKey.keyArn });
  }
}
