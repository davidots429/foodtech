import { ArnFormat, CfnOutput, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import { Construct } from "constructs";

export class PromptObjectIndexStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("prompt object index requires dev and an explicit regional account");
    }

    const tableName = `foodtech-prompt-object-index-${stage}`;
    const tableArn = this.formatArn({
      service: "dynamodb", resource: "table", resourceName: tableName, arnFormat: ArnFormat.SLASH_RESOURCE_NAME,
    });
    const key = new kms.Key(this, "IndexKey", {
      description: "Dedicated encryption for pseudonymous prompt object ownership",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const table = new dynamodb.Table(this, "Index", {
      tableName,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: key,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
      deletionProtection: true,
      removalPolicy: RemovalPolicy.RETAIN,
      resourcePolicy: new iam.PolicyDocument({
        statements: [new iam.PolicyStatement({
          sid: "DenyItemAccessUntilAuthorized",
          effect: iam.Effect.DENY,
          principals: [new iam.AnyPrincipal()],
          actions: [
            "dynamodb:BatchGetItem", "dynamodb:BatchWriteItem", "dynamodb:ConditionCheckItem",
            "dynamodb:DeleteItem", "dynamodb:GetItem", "dynamodb:PutItem",
            "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem",
            "dynamodb:PartiQLDelete", "dynamodb:PartiQLInsert", "dynamodb:PartiQLSelect", "dynamodb:PartiQLUpdate",
          ],
          resources: [tableArn],
        })],
      }),
    });
    new CfnOutput(this, "PromptObjectIndexArn", { value: table.tableArn });
    new CfnOutput(this, "PromptObjectIndexKeyArn", { value: key.keyArn });
  }
}
