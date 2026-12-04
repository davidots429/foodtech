import { CfnOutput, RemovalPolicy, Stack, StackProps, Tags } from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import { grantSyntheticCleanupIdentity, lockSyntheticVersionPurge, syntheticCleanupScope } from "./s3-recovery-synthetic-cleanup.js";

export const fixturePrefix = "trial/restore-v1/";
export const canonicalFixtureId = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

export function fixtureNames(account: string, run: string) {
  const root = `arn:aws:dynamodb:ap-southeast-2:${account}:table/foodtech-synrestore-${run}-`;
  const tables = Object.fromEntries(["billing_ledger", "identity_vault", "link_capsule"].map(purpose => {
    const slug = purpose.replaceAll("_", "-");
    return [purpose, { source_arn: `${root}${slug}-src`, restored_arn: `${root}${slug}-dst` }];
  }));
  return { tables, journalName: `foodtech-synrestore-${run}-journal`,
    source: `foodtech-rf-${run}-src-dev`, restored: `foodtech-rf-${run}-dst-dev` };
}

/** Fresh synthetic data sources only. Nothing is seeded, restored or executed by the stack. */
export class SyntheticRestoreFixtureStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    const run = this.node.tryGetContext("s3RecoveryVerificationSetId");
    if (stage !== "dev" || region !== "ap-southeast-2" || !/^\d{12}$/.test(account) ||
        typeof run !== "string" || !canonicalFixtureId.test(run)) {
      throw new Error("Synthetic restore sources require an exact Sydney development run");
    }
    const names = fixtureNames(account, run);
    const mode = this.node.tryGetContext("s3RecoverySyntheticSeedWrites") ?? "false";
    const existingWriter = this.node.tryGetContext("s3RecoverySyntheticSeederRoleArn");
    const seedOperator = this.node.tryGetContext("s3RecoverySyntheticSeedOperatorRoleArn");
    const roleName = `foodtech-synrestore-${run}-seed`;
    const writer = seedOperator === undefined ? existingWriter : `arn:aws:iam::${account}:role/${roleName}`;
    const validRole = (arn: unknown) => typeof arn === "string" &&
      new RegExp(`^arn:aws:iam::${account}:role/(?:[A-Za-z0-9+=,.@_-]+/)*[A-Za-z0-9+=,.@_-]{1,64}$`).test(arn);
    const keyArn = this.node.tryGetContext("s3RecoverySourceKeyArn");
    if ((mode !== "true" && mode !== "false")
        || (mode === "true" && !validRole(writer))
        || (seedOperator !== undefined && (mode !== "true" || existingWriter !== undefined || !validRole(seedOperator)
          || seedOperator === writer))
        || typeof keyArn !== "string"
        || !new RegExp(`^arn:aws:kms:${region}:${account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$`).test(keyArn)) {
      throw new Error("Synthetic source requires a reviewed key and explicit seeder role when writes are open");
    }

    const cleanup = syntheticCleanupScope(this, account, run);
    if (cleanup && mode === "true") throw new Error("Synthetic seeding and cleanup must be separate phases");
    if (cleanup && cleanup.operator === writer) throw new Error("Synthetic cleanup operator must not be the seeder");
    if (cleanup) {
      const role = grantSyntheticCleanupIdentity(this, cleanup);
      new CfnOutput(this, "SyntheticCleanupRoleArn", { value: role.roleArn });
    }
    if (seedOperator !== undefined) {
      const sourceArns = Object.values(names.tables).map(binding => binding.source_arn);
      const bucketArn = `arn:aws:s3:::${names.source}`;
      const deleted = `${bucketArn}/${fixturePrefix}deleted.txt`;
      const objects = [deleted, `${bucketArn}/${fixturePrefix}replaced.txt`];
      const policy = new iam.ManagedPolicy(this, "SyntheticSeederBoundary", { statements: [
        new iam.PolicyStatement({ actions: ["dynamodb:DescribeTable", "dynamodb:Scan"], resources: sourceArns }),
        new iam.PolicyStatement({ actions: ["dynamodb:PutItem"], resources: sourceArns, conditions: {
          "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [`FIXTURE#${run}`] },
          Null: { "dynamodb:LeadingKeys": "false" }, StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
        } }),
        new iam.PolicyStatement({ actions: ["s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:ListBucketVersions"],
          resources: [bucketArn] }),
        new iam.PolicyStatement({ actions: ["s3:PutObject"], resources: objects, conditions: { StringEquals: {
          "s3:x-amz-server-side-encryption": "aws:kms", "s3:x-amz-server-side-encryption-aws-kms-key-id": keyArn,
        } } }),
        new iam.PolicyStatement({ actions: ["s3:DeleteObject"], resources: [deleted] }),
        new iam.PolicyStatement({ actions: ["kms:GenerateDataKey"], resources: [keyArn],
          conditions: { StringEquals: { "kms:ViaService": `s3.${region}.amazonaws.com`,
            "kms:EncryptionContext:aws:s3:arn": objects } } }),
      ] });
      const role = new iam.Role(this, "SyntheticSeederRole", { roleName, assumedBy: new iam.ArnPrincipal(seedOperator),
        permissionsBoundary: policy, managedPolicies: [policy] });
      new CfnOutput(this, "FixtureSeederRoleArn", { value: role.roleArn });
    }
    Tags.of(this).add("SyntheticRestoreFixture", run);
    const otherWriter = mode === "true" ? { ArnNotEquals: { "aws:PrincipalArn": writer } } : undefined;
    for (const [purpose, binding] of Object.entries(names.tables)) {
      const deny = (sid: string, actions: string[], conditions?: Record<string, unknown>) =>
        new iam.PolicyStatement({ sid, effect: iam.Effect.DENY, actions,
          resources: [binding.source_arn], principals: [new iam.AnyPrincipal()], conditions });
      const statements = [
        deny("NeverChangeFixtureRowsInPlace", ["dynamodb:DeleteItem", "dynamodb:UpdateItem",
          "dynamodb:BatchWriteItem", "dynamodb:PartiQLInsert", "dynamodb:PartiQLDelete", "dynamodb:PartiQLUpdate"]),
        deny("PutRequiresTheReviewedSeeder", ["dynamodb:PutItem"], otherWriter),
        deny("PutRequiresFixturePartition", ["dynamodb:PutItem"],
          { "ForAnyValue:StringNotEquals": { "dynamodb:LeadingKeys": [`FIXTURE#${run}`] } }),
        deny("PutRequiresExplicitLeadingKey", ["dynamodb:PutItem"], { Null: { "dynamodb:LeadingKeys": "true" } }),
      ];
      const source = new dynamodb.Table(this, `Source-${purpose}`, {
        tableName: binding.source_arn.split(":table/")[1],
        partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
        sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
        billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
        encryption: dynamodb.TableEncryption.DEFAULT,
        pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
        removalPolicy: RemovalPolicy.DESTROY,
        resourcePolicy: new iam.PolicyDocument({ statements }),
      });
      new CfnOutput(this, `FixtureSource-${purpose}`, { value: source.tableArn });
    }

    const journal = new dynamodb.Table(this, "FixtureJournal", {
      tableName: names.journalName,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST, encryption: dynamodb.TableEncryption.DEFAULT,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    new CfnOutput(this, "FixtureJournalArn", { value: journal.tableArn });

    const storageKey = kms.Key.fromKeyArn(this, "ReviewedSyntheticSourceKey", keyArn);
    const bucket = new s3.Bucket(this, "SyntheticSource", {
      bucketName: names.source, blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      encryption: s3.BucketEncryption.KMS, encryptionKey: storageKey, bucketKeyEnabled: false,
      enforceSSL: true, versioned: true, removalPolicy: cleanup ? RemovalPolicy.DESTROY : RemovalPolicy.RETAIN,
    });
    bucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: "SyntheticObjectWritesRequireReviewedSeeder", effect: iam.Effect.DENY,
      principals: [new iam.AnyPrincipal()], resources: [bucket.arnForObjects("*")],
      actions: ["s3:PutObject", "s3:DeleteObject"], conditions: otherWriter,
    }));
    bucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: "SyntheticObjectVersionsStayIntact", effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
      resources: [bucket.arnForObjects("*")], actions: ["s3:ReplicateObject",
        "s3:ReplicateDelete", "s3:ReplicateTags"],
    }));
    for (const [sid, header, required] of [
      ["RequireSyntheticSseKms", "s3:x-amz-server-side-encryption", "aws:kms"],
      ["RequireReviewedSyntheticKey", "s3:x-amz-server-side-encryption-aws-kms-key-id", keyArn],
    ]) {
      bucket.addToResourcePolicy(new iam.PolicyStatement({ sid, effect: iam.Effect.DENY, actions: ["s3:PutObject"],
        principals: [new iam.AnyPrincipal()], resources: [bucket.arnForObjects("*")],
        conditions: { StringNotEquals: { [header]: required } } }));
    }
    if (cleanup) {
      bucket.addToResourcePolicy(new iam.PolicyStatement({
        sid: "OnlyCleanupListsVersions", effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
        resources: [bucket.bucketArn], actions: ["s3:ListBucketVersions"],
        conditions: { ArnNotEquals: { "aws:PrincipalArn": cleanup.arn } },
      }));
      bucket.addToResourcePolicy(new iam.PolicyStatement({
        sid: "CleanupNeverReadsObjectContents", effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
        resources: [bucket.arnForObjects("*")], actions: ["s3:GetObject", "s3:GetObjectVersion", "s3:GetObjectTagging",
          "s3:GetObjectVersionTagging"],
      }));
    }
    bucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: "KeepVersioningAndRetentionStable", effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
      resources: [bucket.bucketArn], actions: ["s3:PutBucketVersioning", "s3:PutLifecycleConfiguration",
        "s3:PutReplicationConfiguration"],
    }));
    lockSyntheticVersionPurge(bucket, cleanup, names.source);
    bucket.policy!.applyRemovalPolicy(RemovalPolicy.RETAIN);
    new CfnOutput(this, "FixtureSourceBucket", { value: bucket.bucketName });
    new CfnOutput(this, "FixtureSeedWrites", { value: mode });
    if (cleanup) new CfnOutput(this, "FixtureVersionCleanupRoleArn", { value: cleanup.arn });
  }
}
