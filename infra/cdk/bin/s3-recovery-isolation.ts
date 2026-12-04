import { CfnOutput, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import { reviewedS3RecoveryScope } from "./s3-recovery-access.js";
import { lockSyntheticVersionPurge, syntheticCleanupScope } from "./s3-recovery-synthetic-cleanup.js";
import { syntheticVerificationMetadataReader, verificationRoleName } from "./s3-recovery-verification-scope.js";

/** Isolated replay destination. Application access is never enabled here. */
export class S3RecoveryIsolationStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account) || this.region !== "ap-southeast-2") {
      throw new Error("S3 recovery isolation requires dev and an explicit regional account");
    }
    const { restored, prefix, run } = reviewedS3RecoveryScope(this);
    const keyArn = this.node.tryGetContext("s3RecoveryRestoredKeyArn");
    const keyPattern = new RegExp(`^arn:aws:kms:${this.region}:${this.account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$`);
    if (typeof keyArn !== "string" || !keyPattern.test(keyArn)) {
      throw new Error("s3RecoveryRestoredKeyArn requires the exact reviewed storage key");
    }
    const replayWrites = this.node.tryGetContext("s3RecoveryReplayWrites") ?? "false";
    if (replayWrites !== "true" && replayWrites !== "false") {
      throw new Error("s3RecoveryReplayWrites must be true or false");
    }

    const verify = this.node.tryGetContext("s3RecoveryVerificationReads") ?? "false";
    if ((verify !== "true" && verify !== "false") || (verify === "true" && replayWrites === "true")) {
      throw new Error("S3 verification reads and replay writes must be separate modes");
    }

    const cleanup = syntheticCleanupScope(this, this.account, run);
    if (cleanup && (verify === "true" || replayWrites === "true")) {
      throw new Error("Synthetic cleanup cannot be combined with verification or replay writes");
    }
    const key = kms.Key.fromKeyArn(this, "ReviewedStorageKey", keyArn);
    const bucket = new s3.Bucket(this, "IsolatedRestore", {
      bucketName: restored,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      versioned: true,
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: key,
      removalPolicy: cleanup ? RemovalPolicy.DESTROY : RemovalPolicy.RETAIN,
      enforceSSL: true,
    });
    const role = `arn:aws:iam::${this.account}:role/foodtech-s3-recovery-task-${stage}`;
    const deny = (statement: iam.PolicyStatementProps) => bucket.addToResourcePolicy(new iam.PolicyStatement({
      ...statement, effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()],
    }));
    const otherPrincipal = { ArnNotEquals: { "aws:PrincipalArn": role } };
    const objects = [bucket.arnForObjects("*")];
    if (cleanup) {
      deny({ sid: "OnlyCleanupListsVersions", actions: ["s3:ListBucketVersions"], resources: [bucket.bucketArn],
        conditions: { ArnNotEquals: { "aws:PrincipalArn": cleanup.arn } } });
      deny({ sid: "CleanupNeverReadsObjectContents", actions: ["s3:GetObject", "s3:GetObjectVersion",
        "s3:GetObjectTagging", "s3:GetObjectVersionTagging"], resources: objects });
      deny({ sid: "CleanupNeverListsLatestObjects", actions: ["s3:ListBucket"], resources: [bucket.bucketArn] });
      lockSyntheticVersionPurge(bucket, cleanup, restored);
    } else if (verify === "true") {
      const verifier = `arn:aws:iam::${this.account}:role/${verificationRoleName}`;
      const receipt = syntheticVerificationMetadataReader(this, this.account, run);
      const otherVerifier = { ArnNotEquals: { "aws:PrincipalArn": verifier } };
      const otherLister = receipt ? { ArnNotEquals: { "aws:PrincipalArn": [verifier, receipt.arn] } } : otherVerifier;
      const isVerifier = { ArnEquals: { "aws:PrincipalArn": verifier } };
      deny({ sid: "BlockUnversionedReads", actions: ["s3:ListBucket"], resources: [bucket.bucketArn] });
      deny({ sid: "BlockLatestReadsAndTags", actions: ["s3:GetObject", "s3:GetObjectTagging", "s3:GetObjectVersionTagging"],
        resources: objects });
      deny({ sid: "OnlyVerifierListsVersions", actions: ["s3:ListBucketVersions"],
        resources: [bucket.bucketArn], conditions: otherLister });
      deny({ sid: "OnlyVerifierReadsVersions", actions: ["s3:GetObjectVersion"],
        resources: objects, conditions: otherVerifier });
      if (!run) deny({ sid: "VerifierListsReviewedPrefixOnly", actions: ["s3:ListBucketVersions"],
        resources: [bucket.bucketArn], conditions: { ...isVerifier, StringNotEquals: { "s3:prefix": prefix } } });
    } else {
      deny({ sid: "OnlyRestorerListsObjects", actions: ["s3:ListBucket", "s3:ListBucketVersions"],
        resources: [bucket.bucketArn], conditions: otherPrincipal });
      deny({ sid: "OnlyRestorerReadsObjects", actions: ["s3:GetObject", "s3:GetObjectVersion",
        "s3:GetObjectTagging", "s3:GetObjectVersionTagging"], resources: objects, conditions: otherPrincipal });
    }
    deny({ sid: "RestrictReplayWrites", actions: ["s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"],
      resources: objects, conditions: replayWrites === "true" ? otherPrincipal : undefined });
    deny({ sid: "PreventPurgeAndUntrackedMutation",
      actions: [...(cleanup ? [] : ["s3:DeleteObjectVersion"]), "s3:BypassGovernanceRetention", "s3:PutObjectAcl",
        "s3:PutObjectVersionAcl", "s3:PutObjectVersionTagging", "s3:DeleteObjectTagging",
        "s3:DeleteObjectVersionTagging", "s3:PutObjectRetention", "s3:PutObjectLegalHold",
        "s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags"],
      resources: objects });
    deny({ sid: "KeepVersioningAndRetentionStable",
      actions: ["s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration"],
      resources: [bucket.bucketArn] });
    bucket.policy!.applyRemovalPolicy(RemovalPolicy.RETAIN);
    new CfnOutput(this, "RestoreBucketName", { value: bucket.bucketName });
    new CfnOutput(this, "ReplayWritesEnabled", { value: replayWrites });
  }
}
