import { Stack, StackProps } from "aws-cdk-lib";
import { Construct } from "constructs";
import { createPrivateTlsStore } from "./private-tls-store.js";

export const identityLinkTlsName = "foodtech/identity-link-dev/tls";
export const customerCoreIdentityLinkTlsName = "foodtech/customer-core-identity-link-dev/tls";

export class IdentityLinkTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.account !== "573693340100" || this.region !== "ap-southeast-2") {
      throw new Error("Identity link TLS requires the Foodtech Sydney development account");
    }

    createPrivateTlsStore(this, "IdentityLink", identityLinkTlsName, "private identity link listener");
    createPrivateTlsStore(this, "CustomerCoreIdentityLink", customerCoreIdentityLinkTlsName,
      "customer Core identity link client");
    this.templateOptions.description = "Separate empty TLS stores for the private identity link and its Core client";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
