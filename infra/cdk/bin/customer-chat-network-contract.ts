import { CfnParameter, Fn, Stack } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";

export const customerChatGatewayLabel = "chat-gateway";
export const customerChatInferenceLabel = "chat-inference";
export const customerChatNamespace = "ai-claim.foodtech.internal";
export const customerChatGatewayPort = 8449;
export const customerChatInferencePort = 8450;
export const customerChatGatewayOrigin =
  `https://${customerChatGatewayLabel}.${customerChatNamespace}:${customerChatGatewayPort}`;
export const customerChatInferenceOrigin =
  `https://${customerChatInferenceLabel}.${customerChatNamespace}:${customerChatInferencePort}`;
export const customerChatGatewayLogGroup = "/foodtech/dev/customer-chat-gateway";
export const customerChatInferenceExecutionRole = "foodtech-customer-chat-inference-execution-dev";
export const customerChatInferenceLogGroup = "/foodtech/dev/customer-chat-inference";
export const customerChatModelRepository = "foodtech/tonkatsu-ollama-dev";
export const customerChatInferenceLogStreams = ["relay/relay/*", "ollama/ollama/*"];
export const customerChatManagedInferenceMode = "managed-fargate";


const versionPattern = "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$";

export function customerChatTlsParameters(stack: Stack, prefix: string, storeName: string, includeKey = true) {
  const parameter = (suffix: string, allowedPattern: string, description: string) =>
    new CfnParameter(stack, `${prefix}Tls${suffix}`, { type: "String", allowedPattern, description }).valueAsString;
  const { account, region } = stack;
  return {
    secret: parameter("BundleArn",
      `^arn:aws:secretsmanager:${region}:${account}:secret:${storeName}-[A-Za-z0-9]{6}$`,
      "Complete ARN of the dedicated customer chat TLS bundle"),
    version: parameter("VersionId", versionPattern, "Exact reviewed customer chat TLS bundle version"),
    ...(includeKey ? { key: parameter("KeyArn",
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
      "Dedicated customer chat TLS bundle KMS key ARN") } : {}),
  };
}

export function customerChatTlsInjection(bundle: { secret: string; version: string },
  envPrefix: string, fields: Record<string, string>): ecs.CfnTaskDefinition.SecretProperty[] {
  return Object.entries(fields).map(([name, field]) => ({
    name: `FOODTECH_CUSTOMER_CHAT_${envPrefix}${name}_PEM`,
    valueFrom: Fn.join("", [bundle.secret, `:${field}::`, bundle.version]),
  }));
}

export const customerChatClientFields = {
  SERVER_CERT: "server_cert_pem", CLIENT_CERT: "client_cert_pem", CLIENT_KEY: "client_key_pem",
};
export const customerChatServerFields = {
  SERVER_CERT: "server_cert_pem", SERVER_KEY: "server_key_pem",
  CLIENT_CA: "client_ca_pem", CLIENT_CERT: "client_cert_pem",
};
