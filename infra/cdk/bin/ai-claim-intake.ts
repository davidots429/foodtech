import { CfnParameter, CfnRule, Fn, Stack, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";

export function aiClaimIntake(stack: Stack, stage: string) {
  const { account, region } = stack;
  if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
    throw new Error("AI claim intake requires dev and an explicit regional account");
  }
  const parameter = (name: string, allowedPattern: string) => new CfnParameter(stack, name, {
    type: "String", allowedPattern,
  }).valueAsString;
  const key = (name: string) => parameter(name,
    `^arn:aws:kms:${region}:${account}:key/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`);
  const envelope = key("ClaimIntakeEnvelopeKeyArn");
  const pseudonym = key("ClaimIntakePseudonymKeyArn");
  new CfnRule(stack, "DistinctClaimIntakeKeys", { assertions: [{
    assert: Fn.conditionNot(Fn.conditionEquals(envelope, pseudonym)),
    assertDescription: "Claim intake encryption and pseudonym keys must differ",
  }] });
  const role = new iam.Role(stack, "AiClaimIntakeRole", {
    assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } }),
  });
  const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/foodtech-${name}-dev`;
  const allow = (actions: string[], resource: string, conditions: Record<string, unknown>) => {
    role.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
  };
  const regional = { StringEquals: { "aws:RequestedRegion": region } };
  const addressed = (pk: string[], write = false, txn = false, attributes?: string[]) => ({
    ...regional,
    ...(write ? { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } } : {}),
    ...(txn ? { "ForAnyValue:StringEquals": { "dynamodb:EnclosingOperation": ["TransactWriteItems"] } } : {}),
    "ForAllValues:StringLike": { "dynamodb:LeadingKeys": pk },
    ...(attributes ? { "ForAllValues:StringEquals": { "dynamodb:Attributes": attributes } } : {}),
    Null: { "dynamodb:LeadingKeys": "false", ...(attributes ? { "dynamodb:Attributes": "false" } : {}) },
  });

  const registry = table("ai-execution-registry");
  const queue = "foodtech-ai-claims-dev";
  allow(["sqs:SendMessage"], `arn:aws:sqs:${region}:${account}:${queue}`, regional);
  allow(["kms:GenerateMac"], pseudonym, regional);
  allow(["kms:GenerateDataKey"], envelope, { StringEquals: {
    "aws:RequestedRegion": region, "kms:EncryptionContext:purpose": "AI_CLAIM_CHECK",
    "kms:EncryptionContext:environment": stage, "kms:EncryptionContext:schema_version": "1",
  } });
  allow(["dynamodb:ConditionCheckItem"], table("auth-sessions"),
    addressed(["USER#*"], true, false, ["pk", "epoch", "suspended", "deletion_lock_request"]));
  allow(["dynamodb:PutItem"], table("ai-claims"), addressed(["CLAIM#*"], true, true));
  allow(["dynamodb:DeleteItem"], table("ai-claims"), addressed(["CLAIM#*"], true));
  allow(["dynamodb:GetItem"], registry, addressed([
    "QUOTE#*", "MODEL#*", "CREDENTIAL#*", "EXEC#*",
    "LIMIT#????-??#TENANT#*", "LIMIT#????-??#PROJECT#GLOBAL",
    ...["openai", "anthropic", "google"].map(provider => `LIMIT#????-??#PROVIDER#${provider}`),
  ]));
  allow(["dynamodb:ConditionCheckItem"], registry,
    addressed(["MODEL#*", "CREDENTIAL#*", "EXEC#*"], true));
  allow(["dynamodb:PutItem"], registry, addressed(["QUOTE#*", "CONSENT#*", "EXEC#*"], true, true));
  allow(["dynamodb:UpdateItem"], registry,
    addressed(["QUOTE#*"], true, true, ["pk", "sk", "state", "version", "expires", "tenant_id"]));
  allow(["dynamodb:UpdateItem"], registry,
    addressed(["EXEC#*"], true, true, ["pk", "sk", "state", "version", "tenant_id", "claim_reference", "claim_auth_epoch"]));

  const settings = {
    FOODTECH_SERVICE: "ai-gateway",
    FOODTECH_GATEWAY_BIND_HOST: "0.0.0.0",
    FOODTECH_STAGE: stage,
    AWS_DEFAULT_REGION: region,
    FOODTECH_AI_REGISTRY_TABLE: "foodtech-ai-execution-registry-dev",
    FOODTECH_AUTH_TABLE: "foodtech-auth-sessions-dev",
    FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
    FOODTECH_EXTERNAL_EXECUTION_ENABLED: "true",
    FOODTECH_AI_CLAIM_ENABLED: "true",
    FOODTECH_AI_CLAIM_INTAKE_ONLY: "true",
    FOODTECH_AI_CLAIM_TABLE: queue,
    FOODTECH_AI_CLAIM_QUEUE_URL: `https://sqs.${region}.amazonaws.com/${account}/${queue}`,
    FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN: envelope,
    FOODTECH_AI_CLAIM_PSEUDONYM_KEY_ARN: pseudonym,
    FOODTECH_AI_CLAIM_PSEUDONYM_KEY_VERSION: parameter("ClaimIntakePseudonymKeyVersion", "^[A-Za-z0-9_-]{1,32}$"),
    FOODTECH_AI_CLAIM_POLICY_VERSION: parameter("ClaimIntakePolicyVersion", "^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"),
    FOODTECH_AI_CLAIM_PERFORMANCE_TARGET_SECONDS: parameter("ClaimIntakePerformanceTargetSeconds", "^[1-9][0-9]{0,5}$"),
  };
  return { role, settings };
}
