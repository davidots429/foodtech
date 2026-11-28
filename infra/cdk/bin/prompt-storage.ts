import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";

export class PromptStorageStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("prompt storage requires dev and an explicit regional account");
    }

    const storageKey = new kms.Key(this, "PromptStorageKey", {
      description: "Dedicated storage encryption key for prompt and feedback versions",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const bucket = new s3.Bucket(this, "Prompts", {
      bucketName: `foodtech-prompts-${this.account}-${stage}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: storageKey,
      bucketKeyEnabled: false,
      versioned: true,
      removalPolicy: RemovalPolicy.RETAIN,
      lifecycleRules: [
        { id: "PromptVersionRetention", expiration: Duration.days(90), noncurrentVersionExpiration: Duration.days(7) },
        { id: "ExpiredPromptDeleteMarkers", expiredObjectDeleteMarker: true },
      ],
    });
    const deny = (sid: string, actions: string[], resources: string[], conditions?: iam.PolicyStatementProps["conditions"]) =>
      bucket.addToResourcePolicy(new iam.PolicyStatement({
        sid, effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()], actions, resources, conditions,
      }));
    const objects = bucket.arnForObjects("*");
    deny("RequireTls", ["s3:*"], [bucket.bucketArn, objects], { Bool: { "aws:SecureTransport": false } });
    deny("DenyPromptListingUntilAuthorized", [
      "s3:ListBucket", "s3:ListBucketVersions", "s3:ListBucketMultipartUploads",
    ], [bucket.bucketArn]);
    deny("DenyPromptObjectAccessUntilAuthorized", [
      "s3:GetObject*", "s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject",
      "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts",
      "s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags",
    ], [objects]);
    bucket.policy!.applyRemovalPolicy(RemovalPolicy.RETAIN);

    new CfnOutput(this, "PromptBucketName", { value: bucket.bucketName });
    new CfnOutput(this, "PromptStorageKeyArn", { value: storageKey.keyArn });
  }
}
