import { CfnOutput, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as kms from "aws-cdk-lib/aws-kms";
import { Construct } from "constructs";

export class DeletionAuditReceiptKeyStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("deletion audit receipt key requires dev and an explicit regional account");
    }
    const key = new kms.Key(this, "ReceiptKey", {
      description: "Dedicated HMAC key for deletion audit receipts",
      keySpec: kms.KeySpec.HMAC_256,
      keyUsage: kms.KeyUsage.GENERATE_VERIFY_MAC,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    new CfnOutput(this, "DeletionAuditReceiptKeyArn", { value: key.keyArn });
  }
}
