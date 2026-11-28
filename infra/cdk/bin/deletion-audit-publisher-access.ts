import { CfnOutput, CfnParameter, Stack, StackProps, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

export const deletionAuditPublisherRoleName = "foodtech-deletion-audit-publisher-dev";
export const deletionAuditObjectScope = "deletion/v1/????????????????.json";
const endpointPattern = "^vpce-[a-f0-9]{17}$";
export function validAuditEndpoint(value: unknown): value is string {
  return typeof value === "string" && new RegExp(endpointPattern).test(value);
}

export class DeletionAuditPublisherAccessStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("deletion audit publisher access requires dev and an explicit regional account");
    }
    const parameter = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const keyPattern = `^arn:aws:kms:${this.region}:${this.account}:key/(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|mrk-[a-f0-9]{32})$`;
    const auditKey = parameter("AuditBucketKeyArn", keyPattern, "Reviewed Event Audit bucket encryption key");
    const dispatchKey = parameter("AuditDispatchKeyArn", keyPattern, "Reviewed audit coordination table encryption key");
    const s3Endpoint = parameter("AuditS3EndpointId", endpointPattern, "Reviewed S3 gateway endpoint");
    const dynamoEndpoint = parameter("AuditDynamoEndpointId", endpointPattern, "Reviewed DynamoDB gateway endpoint");
    const tableName = "foodtech-audit-dispatch-dev";
    const table = `arn:aws:dynamodb:${this.region}:${this.account}:table/${tableName}`;
    const object = `arn:aws:s3:::foodtech-event-audit-${this.account}-dev/${deletionAuditObjectScope}`;
    const regional = { "aws:RequestedRegion": this.region };
    const s3Scope = { ...regional, "aws:SourceVpce": s3Endpoint, "s3:ResourceAccount": this.account };
    const keyScope = {
      "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": ["EVENT_AUDIT#DELETION#V1"] },
      Null: { "dynamodb:LeadingKeys": "false" },
    };
    const dynamoScope = { ...regional, "aws:SourceVpce": dynamoEndpoint };

    const outboxStatements: iam.PolicyStatement[] = [];
    if (this.node.tryGetContext("deletionAuditOutboxDelivery") === "true") {
      const outboxKey = parameter("AuditOutboxTableKeyArn", keyPattern, "Reviewed deletion progress table encryption key");
      const progressName = "foodtech-deletion-progress-dev";
      const progress = `arn:aws:dynamodb:${this.region}:${this.account}:table/${progressName}`;
      outboxStatements.push(
        new iam.PolicyStatement({
          sid: "DeliverExactAuditOutboxCommand",
          actions: ["dynamodb:GetItem", "dynamodb:UpdateItem"],
          resources: [progress],
          conditions: {
            StringEquals: dynamoScope,
            "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": ["OUTBOX#DELETION_AUDIT"] },
            Null: { "dynamodb:LeadingKeys": "false", "dynamodb:EnclosingOperation": "true" },
            StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
          },
        }),
        new iam.PolicyStatement({
          sid: "UseAuditOutboxTableKeyViaDynamoDb",
          actions: ["kms:Decrypt"], resources: [outboxKey],
          conditions: { StringEquals: { ...regional, "kms:ViaService": `dynamodb.${this.region}.amazonaws.com`,
            "kms:EncryptionContext:aws:dynamodb:subscriberId": this.account,
            "kms:EncryptionContext:aws:dynamodb:tableName": progressName } },
        }),
      );
    }

    const policy = new iam.ManagedPolicy(this, "PublisherPolicy", {
      description: "Bound audit publishing to the private deletion chain and coordination partition",
      statements: [
        new iam.PolicyStatement({ sid: "ReadAuditObject", actions: ["s3:GetObject"], resources: [object],
          conditions: { StringEquals: s3Scope } }),
        new iam.PolicyStatement({ sid: "AppendAuditObjectConditionally", actions: ["s3:PutObject"], resources: [object],
          conditions: { StringEquals: { ...s3Scope, "s3:if-none-match": "*",
            "s3:x-amz-server-side-encryption": "aws:kms",
            "s3:x-amz-server-side-encryption-aws-kms-key-id": auditKey } } }),
        new iam.PolicyStatement({ sid: "ReadAuditDispatchPartition", actions: ["dynamodb:GetItem"], resources: [table],
          conditions: { ...keyScope, StringEquals: dynamoScope,
            Null: { ...keyScope.Null, "dynamodb:EnclosingOperation": "true" } } }),
        new iam.PolicyStatement({ sid: "TransactAuditDispatchPartition", actions: ["dynamodb:PutItem", "dynamodb:UpdateItem"],
          resources: [table], conditions: { ...keyScope, StringEquals: dynamoScope,
            "ForAnyValue:StringEquals": { "dynamodb:EnclosingOperation": ["TransactWriteItems"] },
            StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } } }),
        new iam.PolicyStatement({ sid: "UseAuditObjectKeyViaS3", actions: ["kms:Decrypt", "kms:GenerateDataKey"],
          resources: [auditKey], conditions: { StringEquals: { ...regional, "kms:ViaService": `s3.${this.region}.amazonaws.com` },
            StringLike: { "kms:EncryptionContext:aws:s3:arn": object } } }),
        new iam.PolicyStatement({ sid: "UseAuditDispatchKeyViaDynamoDb", actions: ["kms:Decrypt"],
          resources: [dispatchKey], conditions: { StringEquals: { ...regional,
            "kms:ViaService": `dynamodb.${this.region}.amazonaws.com`,
            "kms:EncryptionContext:aws:dynamodb:subscriberId": this.account,
            "kms:EncryptionContext:aws:dynamodb:tableName": tableName } } }),
        ...outboxStatements,
      ],
    });
    const role = new iam.Role(this, "PublisherRole", {
      roleName: deletionAuditPublisherRoleName,
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
        StringEquals: { "aws:SourceAccount": this.account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${this.region}:${this.account}:*` },
      } }),
      managedPolicies: [policy],
      permissionsBoundary: policy,
    });
    new CfnOutput(this, "PublisherRoleArn", { value: role.roleArn });
  }
}
