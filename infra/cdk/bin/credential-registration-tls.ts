import { Stack, StackProps, Token } from "aws-cdk-lib";
import { Construct } from "constructs";
import { credentialRegistrationTlsName, customerCoreRegistrationTlsName } from "./credential-registration-network-contract.js";
import { createPrivateTlsStore } from "./private-tls-store.js";

export class CredentialRegistrationTlsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || this.region !== "ap-southeast-2" || Token.isUnresolved(this.account) ||
        !/^\d{12}$/.test(this.account)) {
      throw new Error("Credential registration TLS requires dev and an explicit regional account");
    }

    createPrivateTlsStore(this, "Registration", credentialRegistrationTlsName, "credential registration server");
    createPrivateTlsStore(this, "CustomerCore", customerCoreRegistrationTlsName, "customer Core registration client");
    this.templateOptions.description = "Separate empty TLS stores for credential registration and its customer Core client";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
