import { Stack } from "aws-cdk-lib";
import { Construct } from "constructs";
import { reviewedS3RecoveryScope } from "./s3-recovery-access.js";
import { fixtureNames } from "./s3-recovery-synthetic-fixture.js";

export const verificationRoleName = "foodtech-s3-recovery-verify-task-dev";

export function syntheticVerificationMetadataReader(scope: Construct, account: string, run: string | undefined) {
  const operator = scope.node.tryGetContext("s3RecoverySyntheticEvidenceReaderOperatorRoleArn");
  if (operator === undefined) return undefined;
  const rolePattern = new RegExp(`^arn:aws:iam::${account}:role/(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$`);
  if (run === undefined || typeof operator !== "string" || !rolePattern.test(operator)) {
    throw new Error("Synthetic receipt metadata reader requires one exact fixture and a same-account operator role");
  }
  const roleName = `foodtech-synrestore-${run}-receipt`;
  const arn = `arn:aws:iam::${account}:role/${roleName}`;
  if ([arn, `arn:aws:iam::${account}:role/foodtech-synrestore-${run}-seed`,
       `arn:aws:iam::${account}:role/foodtech-synrestore-${run}-clean`].includes(operator)) {
    throw new Error("Synthetic receipt operator must not be the receipt, seeder or cleanup role");
  }
  return { operator, roleName, arn };
}

export function verificationScope(scope: Construct, stage: string) {
  const { account, region } = Stack.of(scope);
  if (stage !== "dev" || region !== "ap-southeast-2" || !/^\d{12}$/.test(account)) {
    throw new Error("S3 recovery verification requires an explicit Sydney development account");
  }
  const { source, restored, prefix, synthetic, journalName, journalArn: progress, journalPk } = reviewedS3RecoveryScope(scope);
  if (![source, restored].every(name => /^foodtech-[a-z0-9-]{0,49}[a-z0-9]-dev$/.test(name))) {
    throw new Error("S3 verification requires development buckets");
  }
  const required = (name: string, pattern: RegExp) => {
    const value = scope.node.tryGetContext(name);
    if (typeof value !== "string" || !pattern.test(value)) throw new Error(`${name} requires a reviewed value`);
    return value;
  };
  const uuid = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
  const recoveryId = required("s3RecoveryVerificationSetId", uuid);
  const names = fixtureNames(account, recoveryId);
  const attemptId = required("s3RecoveryAttemptId", uuid);
  const restoreAt = required("s3RecoveryRestoreAt", /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
  const stamp = new Date(restoreAt);
  if (!Number.isFinite(stamp.getTime()) || stamp.toISOString() !== restoreAt.replace("Z", ".000Z")) {
    throw new Error("Invalid S3 verification restore date");
  }
  const planDigest = required("s3RecoveryPlanDigest", /^[a-f0-9]{64}$/);
  const keyPattern = new RegExp(`^arn:aws:kms:${region}:${account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$`);
  const keys = {
    source: required("s3RecoverySourceKeyArn", keyPattern),
    restored: required("s3RecoveryRestoredKeyArn", keyPattern),
    mapping: required("s3RecoveryMappingKeyArn", keyPattern),
    progress: synthetic ? undefined : required("s3RecoveryProgressKeyArn", keyPattern),
  };
  if ([keys.source, keys.restored, keys.progress].includes(keys.mapping)) {
    throw new Error("S3 verification mapping key must be separate from storage keys");
  }
  const maxSteps = Number(required("s3RecoveryVerificationMaxSteps", /^(?:[1-9]\d{0,3}|10000)$/));
  const maxBytes = Number(required("s3RecoveryVerificationMaxBytes", /^[1-9]\d{0,8}$/));
  const fixed = { identity_vault: "identity-vault", link_capsule: "link-capsule", billing_ledger: "billing-ledger" };
  const optional = { auth: "auth-sessions", ai_execution: "ai-execution-registry", ai_credentials: "ai-credential-vault",
    cooking: "cooking-jobs", source_access: "source-access", prompts: "prompt-object-index",
    tier: "tier-requests", data: "data-flow" } as const;
  const extra = scope.node.tryGetContext("s3RecoveryVerificationAdditionalStores") ?? "";
  if (synthetic && extra !== "") throw new Error("Synthetic recovery fixture forbids additional stores");
  if (typeof extra !== "string") throw new Error("S3 verification store selection must be a string");
  const choices = extra === "" ? [] : extra.split(",");
  if (new Set(choices).size !== choices.length || choices.some(choice => !Object.hasOwn(optional, choice))) {
    throw new Error("Unknown or repeated S3 verification store purpose");
  }
  const stems = { ...fixed, ...Object.fromEntries(choices.map(choice => [choice, optional[choice as keyof typeof optional]])) };
  const tableRoot = `arn:aws:dynamodb:${region}:${account}:table/foodtech-`;
  const tables = synthetic ? names.tables : Object.fromEntries(Object.entries(stems).map(([purpose, stem]) => [purpose, {
    source_arn: `${tableRoot}${stem}-dev`, restored_arn: `${tableRoot}${stem}-restore-${recoveryId}`,
  }]));
  const taskRole = `arn:aws:iam::${account}:role/${verificationRoleName}`;
  const fixtureScans = synthetic ? Object.values(tables).flatMap(table => [table.source_arn, table.restored_arn]) : [];
  const manifest = JSON.stringify({ account, recovery_id: recoveryId, restore_at: restoreAt, tables,
    ...(synthetic ? { synthetic_fixture: true } : {}),
    s3: { source_bucket: source, restored_bucket: restored, prefix, journal_attempt_id: attemptId,
      replay_plan_digest: planDigest, mapping_key_arn: keys.mapping, restored_key_arn: keys.restored, max_steps: maxSteps },
  });
  return { source, restored, prefix, account, region, keys, tables, progress, journalName, journalPk, taskRole, maxBytes, maxSteps, synthetic,
    fixtureRun: synthetic ? recoveryId : undefined,
    manifest, attemptId, planDigest, fixtureScans,
    sourceBucketArn: `arn:aws:s3:::${source}`, restoredBucketArn: `arn:aws:s3:::${restored}`,
    sourceObjectArn: `arn:aws:s3:::${source}/${prefix}*`, restoredObjectArn: `arn:aws:s3:::${restored}/${prefix}*` };
}
