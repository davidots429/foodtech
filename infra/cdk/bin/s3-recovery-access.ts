import { CfnOutput, CfnParameter, Stack, StackProps, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";
import { createHash } from "node:crypto";
import { canonicalFixtureId, fixtureNames, fixturePrefix } from "./s3-recovery-synthetic-fixture.js";

export function reviewedS3RecoveryScope(scope: Construct) {
  const bucket = (name: string) => {
    const value = scope.node.tryGetContext(name);
    if (typeof value !== "string" || !/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(value)) {
      throw new Error(`${name} must specify a reviewed S3 bucket`);
    }
    return value;
  };
  const source = bucket("s3RecoverySourceBucket");
  const restored = bucket("s3RecoveryRestoredBucket");
  const prefix = scope.node.tryGetContext("s3RecoveryObjectPrefix");
  if (source === restored || typeof prefix !== "string" || prefix.length > 900 ||
      !/^(?:[A-Za-z0-9_-]+\/)+$/.test(prefix)) {
    throw new Error("S3 recovery needs distinct buckets and an exact nonempty object prefix");
  }

  const fixtureMode = scope.node.tryGetContext("s3RecoveryVerificationSynthetic") ?? "false";
  if (fixtureMode !== "true" && fixtureMode !== "false") throw new Error("Invalid synthetic verification mode");
  const synthetic = fixtureMode === "true";
  const { account, region } = Stack.of(scope);
  let journalName = "foodtech-deletion-progress-dev";
  let fixtureRun: string | undefined;
  if (synthetic) {
    const run = scope.node.tryGetContext("s3RecoveryVerificationSetId");
    if (typeof run !== "string" || !canonicalFixtureId.test(run)) throw new Error("Exact synthetic restore run required");
    const names = fixtureNames(account, run);
    if (source !== names.source || restored !== names.restored || prefix !== fixturePrefix) {
      throw new Error("S3 recovery fixture buckets and prefix must match the explicit same-run scope");
    }
    journalName = names.journalName;
    fixtureRun = run;
  } else if (source.startsWith("foodtech-rf-") || restored.startsWith("foodtech-rf-")) {
    throw new Error("S3 recovery fixture buckets require explicit synthetic scope");
  }
  const journalArn = `arn:aws:dynamodb:${region}:${account}:table/${journalName}`;
  const journalPk = "S3_RECOVERY#" + createHash("sha256").update(JSON.stringify([account, restored])).digest("hex");
  return { source, restored, prefix, synthetic, journalName, journalArn, journalPk, run: fixtureRun };
}

/** Opt-in role definitions for one reviewed recovery destination and scope. */
export class S3RecoveryAccessStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account) || this.region !== "ap-southeast-2") {
      throw new Error("S3 recovery access requires dev and an explicit regional account");
    }
    const { source, restored, prefix, synthetic, journalName, journalArn: progress, journalPk } = reviewedS3RecoveryScope(this);

    const key = (name: string, description: string) => new CfnParameter(this, name, { type: "String", description,
      allowedPattern: `^arn:aws:kms:${this.region}:${this.account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$` }).valueAsString;
    const sourceKey = key("SourceKeyArn", "Existing reviewed source S3 SSE-KMS key");
    const restoredKey = key("RestoredKeyArn", "Existing reviewed isolated S3 SSE-KMS key");
    const mappingKey = key("MappingKeyArn", "Existing reviewed recovery mapping envelope key");
    const progressKey = synthetic ? undefined : key("ProgressStorageKeyArn", "Existing reviewed deletion progress DynamoDB SSE key");
    const bucketArn = (name: string) => `arn:aws:s3:::${name}`;
    const objectArn = (name: string) => `${bucketArn(name)}/${prefix}*`;
    const regional = { "aws:RequestedRegion": this.region };
    const owner = { ...regional, "s3:ResourceAccount": this.account };

    // IAM Policy Autopilot 0.4.0 baseline for the replay and journal Python
    // paths. Materialize exact resources/operations and add the SDK's envelope-key context.
    const statements: iam.PolicyStatementProps[] = [
      { sid: "ReadVersioning", actions: ["s3:GetBucketVersioning"], resources: [bucketArn(source), bucketArn(restored)],
        conditions: { StringEquals: owner } },
      { sid: "ListOnlyReviewedVersions", actions: ["s3:ListBucketVersions"], resources: [bucketArn(source), bucketArn(restored)],
        conditions: { StringEquals: { ...owner, "s3:prefix": prefix } } },
      { sid: "ReadPinnedObjectVersions", actions: ["s3:GetObjectVersion"], resources: [objectArn(source), objectArn(restored)],
        conditions: { StringEquals: owner } },
      { sid: "CopyOnlyReviewedSourceToEncryptedRestore", actions: ["s3:PutObject"], resources: [objectArn(restored)],
        conditions: {
          StringEquals: { ...owner, "s3:x-amz-server-side-encryption": "aws:kms",
            "s3:x-amz-server-side-encryption-aws-kms-key-id": restoredKey },
          StringLike: { "s3:x-amz-copy-source": [`${source}/${prefix}*`, `/${source}/${prefix}*`] },
        } },
      { sid: "ReplayMarkersAndTagsOnRestoreOnly", actions: ["s3:DeleteObject", "s3:PutObjectTagging"],
        resources: [objectArn(restored)], conditions: { StringEquals: owner } },
      { sid: "NeverPurgeVersions", effect: iam.Effect.DENY,
        actions: ["s3:DeleteObjectVersion", "s3:BypassGovernanceRetention"], resources: ["*"] },
      { sid: "NeverWriteOutsideRestore", effect: iam.Effect.DENY,
        actions: ["s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"], notResources: [objectArn(restored)] },
      { sid: "WriteOnlyThisBucketJournal", actions: ["dynamodb:PutItem", "dynamodb:UpdateItem"],
        resources: [progress], conditions: {
          StringEquals: synthetic ? regional : { ...regional, "dynamodb:ReturnValues": "NONE" },
          ...(synthetic ? { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } } : {}),
          "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [journalPk] },
          Null: { "dynamodb:LeadingKeys": "false" },
        } },
      { sid: "EncryptMappingOnly", actions: ["kms:GenerateDataKey"], resources: [mappingKey],
        conditions: { StringEquals: { ...regional, "kms:EncryptionContext:purpose": "S3_RECOVERY_MAPPING",
          "kms:EncryptionContext:journal": progress },
          Null: { "kms:EncryptionContext:attempt_id": "false", "kms:EncryptionContext:plan_digest": "false",
            "kms:EncryptionContext:index": "false" } } },
      ...(progressKey ? [{ sid: "UseOnlyProgressStorageKey", actions: ["kms:Decrypt"], resources: [progressKey],
        conditions: { StringEquals: { ...regional, "kms:ViaService": `dynamodb.${this.region}.amazonaws.com`,
          "kms:EncryptionContext:aws:dynamodb:subscriberId": this.account,
          "kms:EncryptionContext:aws:dynamodb:tableName": journalName } } }] : []),
      { sid: "ObserveOwnCallerIdentity", actions: ["sts:GetCallerIdentity"], resources: ["*"],
        conditions: { StringEquals: regional } },
    ];
    for (const [name, kmsArn, target, actions] of [
      ["SourceStorageDecrypt", sourceKey, source, ["kms:Decrypt"]],
      ["RestoreStorageEncryption", restoredKey, restored, ["kms:Decrypt", "kms:GenerateDataKey"]],
    ] as const) {
      statements.push({ sid: name, actions: [...actions], resources: [kmsArn],
        conditions: { StringEquals: { ...regional, "kms:ViaService": `s3.${this.region}.amazonaws.com` },
          StringLike: { "kms:EncryptionContext:aws:s3:arn": [bucketArn(target), objectArn(target)] } },
      });
    }
    const boundary = new iam.ManagedPolicy(this, "WorkloadPolicy", {
      description: "Bound S3 recovery operations to the reviewed buckets, prefix and journal partition",
      statements: statements.map(statement => new iam.PolicyStatement(statement)),
    });
    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", {
      conditions: { StringEquals: { "aws:SourceAccount": this.account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${this.region}:${this.account}:*` } },
    });
    const role = new iam.Role(this, "TaskRole", { roleName: `foodtech-s3-recovery-task-${stage}`,
      assumedBy: trust(), managedPolicies: [boundary], permissionsBoundary: boundary });
    const execution = new iam.Role(this, "ExecutionRole", { roleName: `foodtech-s3-recovery-execution-${stage}`,
      assumedBy: trust() });
    execution.addToPolicy(new iam.PolicyStatement({ actions: ["ecr:GetAuthorizationToken"], resources: ["*"],
      conditions: { StringEquals: regional } }));
    execution.addToPolicy(new iam.PolicyStatement({ actions: ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
      "ecr:BatchCheckLayerAvailability"], resources: [`arn:aws:ecr:${this.region}:${this.account}:repository/foodtech/maintenance-${stage}`],
      conditions: { StringEquals: regional } }));
    execution.addToPolicy(new iam.PolicyStatement({ actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
      resources: [`arn:aws:logs:${this.region}:${this.account}:log-group:/foodtech/${stage}/s3-recovery:*`],
      conditions: { StringEquals: regional } }));
    new CfnOutput(this, "TaskRoleArn", { value: role.roleArn });
    new CfnOutput(this, "ExecutionRoleArn", { value: execution.roleArn });
  }
}
