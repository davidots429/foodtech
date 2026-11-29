import { customerCoreKeyConditions } from "./customer-core-runtime.js";

export const adminApiRepository = "foodtech/business-api";
export const adminWebRepository = "foodtech/admin-web-dev";
export const adminAuthTable = "foodtech-auth-sessions-dev";
export const adminTierTable = "foodtech-tier-requests-dev";
export const adminPort = 8080;

interface Permission {
  actions: string[];
  resource: string;
  conditions: Record<string, object>;
}

export function adminExecutionPermissions(name: "bff" | "web", account: string, region: string) {
  const logGroupName = name === "bff" ? "/foodtech/dev/admin-api" : "/foodtech/dev/admin-web";
  const repository = name === "bff" ? adminApiRepository : adminWebRepository;
  return {
    logGroupName,
    token: { actions: ["ecr:GetAuthorizationToken"], resource: "*" },
    pull: {
      actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      resource: `arn:aws:ecr:${region}:${account}:repository/${repository}`,
    },
    logs: {
      actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
      resource: `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:app/${name}/*`,
    },
  };
}

export function adminDynamoPermissions(
  account: string, region: string, equals: Record<string, string>, endpoint = false,
): Permission[] {
  const auth = `arn:aws:dynamodb:${region}:${account}:table/${adminAuthTable}`;
  const tier = `arn:aws:dynamodb:${region}:${account}:table/${adminTierTable}`;
  // Endpoint condition wildcards need six fixed characters. Subjects are opaque,
  // but the application accepts only these ASCII first characters.
  const user = endpoint ? [..."ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"]
    .map(first => `USER#${first}*`) : ["USER#?*"];
  const tenant = endpoint ? "TENANT#*" : "TENANT#?*";
  const keys = (...key: string[]) => customerCoreKeyConditions(key, equals);
  const token = endpoint ? "*" : "?".repeat(43);
  const flow = keys(`ADMIN#FLOW#${token}`);
  const session = keys(`ADMIN#SESSION#${token}`);
  const projected = (fields: string[], ...key: string[]) => ({
    ...keys(...key),
    "ForAllValues:StringEquals": { "dynamodb:Attributes": fields },
    Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
    StringEquals: { ...equals, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
  });
  return [
    { actions: ["dynamodb:PutItem"], resource: auth, conditions: flow },
    { actions: ["dynamodb:DeleteItem"], resource: auth,
      conditions: { ...flow, StringEquals: { ...equals, "dynamodb:ReturnValues": "ALL_OLD" } } },
    { actions: ["dynamodb:GetItem", "dynamodb:PutItem"], resource: auth, conditions: session },
    { actions: ["dynamodb:DeleteItem"], resource: auth,
      conditions: { ...session, StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE", "ALL_OLD"] } } },
    { actions: ["dynamodb:UpdateItem"], resource: auth,
      conditions: { ...session, StringEqualsIfExists: { "dynamodb:ReturnValues": ["NONE", "ALL_NEW"] } } },
    { actions: ["dynamodb:GetItem"], resource: auth,
      conditions: projected(["pk", "epoch", "suspended", "deletion_lock_request", "admin_blocked"], ...user) },
    { actions: ["dynamodb:ConditionCheckItem"], resource: auth,
      conditions: customerCoreKeyConditions(user, equals, "condition-check") },
    { actions: ["dynamodb:Query"], resource: `${tier}/index/PendingRequests`,
      conditions: projected(["pk", "sk", "queue_status", "queue_sort", "subject", "application_id"], "REQUESTED") },
    { actions: ["dynamodb:GetItem"], resource: tier, conditions: keys(tenant) },
    { actions: ["dynamodb:PutItem"], resource: tier,
      conditions: customerCoreKeyConditions([tenant], equals, "mutation") },
  ];
}

export function adminRefreshPermissions(key: string, equals: Record<string, string>, endpoint = false): Permission {
  return {
    actions: ["kms:GenerateDataKey", "kms:Decrypt"], resource: key,
    conditions: {
      StringEquals: {
        ...equals,
        "kms:EncryptionContext:purpose": "COGNITO_REFRESH_TOKEN",
        "kms:EncryptionContext:environment": "dev",
        "kms:EncryptionContext:schema_version": "1",
        "kms:EncryptionContext:surface": "admin",
      },
      ...(endpoint ? { Null: { "kms:EncryptionContext:session_hash": "false" } }
        : { StringLike: { "kms:EncryptionContext:session_hash": "?".repeat(64) } }),
    },
  };
}
