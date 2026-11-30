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

    for (const [id, name, peer] of [
      ["IdentityLink", identityLinkTlsName, "private identity link listener"],
      ["CustomerCoreIdentityLink", customerCoreIdentityLinkTlsName, "customer Core identity link client"],
    ]) {
      const key = createPrivateTlsStore(this, id, name, peer);
      const policy = key.keyPolicy;
      const crypto = policy.Statement.find((entry: { Sid: string }) =>
        entry.Sid === "CryptographyThroughOwnSecretNamespace");
      const context = "kms:EncryptionContext:SecretARN";
      const prefix = `arn:aws:secretsmanager:${this.region}:${this.account}:secret:${name}-`;
      // Secrets Manager appends six characters to every Secret ARN. An
      // additional character after this prefix would belong to another name.
      crypto.Condition.StringLike[context] = `${prefix}*`;
      crypto.Condition.StringNotLike = { [context]: `${prefix}???????*` };
      key.keyPolicy = policy;
    }
    this.templateOptions.description = "Separate empty TLS stores for the private identity link and its Core client";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
