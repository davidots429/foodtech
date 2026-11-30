import { CfnOutput, RemovalPolicy, Stack } from "aws-cdk-lib";
import * as kms from "aws-cdk-lib/aws-kms";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import { readFileSync } from "node:fs";
import { join } from "node:path";

export function createPrivateTlsStore(stack: Stack, prefix: string, name: string, service: string, family?: string): kms.CfnKey {
  const label = family ? `${family} ${service}` : service;
  const keyPolicy = JSON.parse(
    readFileSync(join(__dirname, "../../containers/private-rest-key-policy.json"), "utf8")
      .replaceAll("__ACCOUNT__", stack.account)
      .replaceAll("__REGION__", stack.region)
      .replace("__SECRET_NAME__-*", `${name}-??????`),
  );
  const key = new kms.CfnKey(stack, `${prefix}TlsKey`, {
    description: `Regional storage key for the dedicated ${label} TLS bundle`,
    enabled: true,
    enableKeyRotation: true,
    multiRegion: false,
    keyPolicy,
    keySpec: "SYMMETRIC_DEFAULT",
    keyUsage: "ENCRYPT_DECRYPT",
    pendingWindowInDays: 7,
  });
  key.applyRemovalPolicy(RemovalPolicy.RETAIN);
  key.addMetadata("com.aws.cloudformation.Context", {
    why: `Keep ${service} TLS encryption isolated to the dedicated Secret namespace`,
    must: ["Delegate cryptography only through regional Secrets Manager for this Secret name",
      "The execution role policy binds the complete ARN after stack creation"],
  });

  const secret = new secretsmanager.CfnSecret(stack, `${prefix}TlsBundle`, {
    name: name,
    description: `Empty ${label} TLS store initialized separately under explicit review`,
    kmsKeyId: key.attrArn,
  });
  secret.applyRemovalPolicy(RemovalPolicy.RETAIN);
  secret.addMetadata("com.aws.cloudformation.Context", {
    why: `Store only the ${service} TLS bundle under the separate ${service} execution boundary`,
    must: ["Supply no Secret value or automatic rotation in this stack",
      "Review initialization and pin the resulting version ID before Task execution"],
  });
  new CfnOutput(stack, `${prefix}TlsBundleArn`, { value: secret.ref });
  new CfnOutput(stack, `${prefix}TlsKeyArn`, { value: key.attrArn });
  return key;
}
