import { CfnOutput, RemovalPolicy, Stack, StackProps, Tags } from "aws-cdk-lib";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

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
    const writer = this.node.tryGetContext("s3RecoverySyntheticSeederRoleArn");
    const keyArn = this.node.tryGetContext("s3RecoverySourceKeyArn");
    if ((mode !== "true" && mode !== "false")
        || (mode === "true" && (typeof writer !== "string"
          || !new RegExp(`^arn:aws:iam::${account}:role/[a-zA-Z0-9+=,.@_/-]{1,160}$`).test(writer)))
        || typeof keyArn !== "string"
        || !new RegExp(`^arn:aws:kms:${region}:${account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$`).test(keyArn)) {
      throw new Error("Synthetic source requires a reviewed key and explicit seeder role when writes are open");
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
      enforceSSL: true, versioned: true, removalPolicy: RemovalPolicy.RETAIN,
    });
    bucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: "SyntheticObjectWritesRequireReviewedSeeder", effect: iam.Effect.DENY,
      principals: [new iam.AnyPrincipal()], resources: [bucket.arnForObjects("*")],
      actions: ["s3:PutObject", "s3:DeleteObject"], conditions: otherWriter,
    }));
    bucket.addToResourcePolicy(new iam.PolicyStatement({
      sid: "SyntheticObjectVersionsStayIntact", effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
      resources: [bucket.arnForObjects("*")], actions: ["s3:DeleteObjectVersion", "s3:ReplicateObject",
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
    bucket.policy!.applyRemovalPolicy(RemovalPolicy.RETAIN);
    new CfnOutput(this, "FixtureSourceBucket", { value: bucket.bucketName });
    new CfnOutput(this, "FixtureSeedWrites", { value: mode });
  }
}
