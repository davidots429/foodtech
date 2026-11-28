import { CfnOutput, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as kms from "aws-cdk-lib/aws-kms";
import { Construct } from "constructs";

export class BillingLedgerStorageStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("billing ledger storage requires dev and an explicit regional account");
    }

    const key = new kms.Key(this, "LedgerStorageKey", {
      description: "Dedicated encryption key for the development billing ledger",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const ledger = new dynamodb.Table(this, "Ledger", {
      tableName: `foodtech-billing-ledger-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.CUSTOMER_MANAGED,
      encryptionKey: key,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
      deletionProtection: true,
      timeToLiveAttribute: "detail_expires_at",
      removalPolicy: RemovalPolicy.RETAIN,
    });

    new CfnOutput(this, "LedgerTableArn", { value: ledger.tableArn });
    new CfnOutput(this, "LedgerStorageKeyArn", { value: key.keyArn });
  }
}
