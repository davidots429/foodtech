import { Stack, StackProps, Token } from "aws-cdk-lib";
import { Construct } from "constructs";
import { createPrivateTlsStore } from "./private-tls-store.js";

export const claimIntakeTlsName = "foodtech/ai-claim-intake-dev/tls";
export const claimBusinessTlsName = "foodtech/ai-claim-business-api-dev/tls";

export class AiClaimIntakeTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("AI claim intake TLS requires dev and an explicit regional account");
    }
    createPrivateTlsStore(this, "Intake", claimIntakeTlsName, "external AI claim intake");
    createPrivateTlsStore(this, "Business", claimBusinessTlsName, "Business API external AI client");
    this.templateOptions.description = "Separate empty TLS stores for AI claim intake and its Business API client";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
