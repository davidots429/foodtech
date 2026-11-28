import { CfnOutput, Duration, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as s3 from "aws-cdk-lib/aws-s3";
import { Construct } from "constructs";
import { deletionAuditObjectScope, deletionAuditPublisherRoleName, validAuditEndpoint } from "./deletion-audit-publisher-access.js";

export class EventAuditStorageStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("event audit storage requires dev and an explicit regional account");
    }

    const retentionDays = this.node.tryGetContext("eventAuditRetentionDays");
    if (typeof retentionDays !== "string" || !/^[1-9][0-9]{0,3}$/.test(retentionDays) || Number(retentionDays) > 1095) {
      throw new Error("eventAuditRetentionDays requires an explicit value from 1 to 1095");
    }
    const retention = Duration.days(Number(retentionDays));
    const publishing = this.node.tryGetContext("eventAuditPublisherAccess") ?? "false";
    const publisherEndpoint = this.node.tryGetContext("eventAuditPublisherS3Endpoint");
    if ((publishing !== "true" && publishing !== "false")
        || (publishing === "true" && !validAuditEndpoint(publisherEndpoint))) {
      throw new Error("event audit publishing requires an explicit S3 gateway endpoint");
    }
    const key = new kms.Key(this, "AuditStorageKey", {
      description: "Dedicated encryption key for Event Audit evidence",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const bucket = new s3.Bucket(this, "EventAudit", {
      bucketName: `foodtech-event-audit-${this.account}-${stage}`,
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      objectOwnership: s3.ObjectOwnership.BUCKET_OWNER_ENFORCED,
      encryption: s3.BucketEncryption.KMS,
      encryptionKey: key,
      bucketKeyEnabled: false,
      versioned: true,
      objectLockEnabled: true,
      objectLockDefaultRetention: s3.ObjectLockRetention.governance(retention),
      removalPolicy: RemovalPolicy.RETAIN,
      lifecycleRules: [
        { id: "ExpireAuditEvidence", expiration: retention, noncurrentVersionExpiration: Duration.days(1) },
        { id: "ExpiredAuditDeleteMarkers", expiredObjectDeleteMarker: true },
      ],
    });

    const deny = (sid: string, actions: string[], resources: string[], conditions?: iam.PolicyStatementProps["conditions"]) =>
      bucket.addToResourcePolicy(new iam.PolicyStatement({
        sid, effect: iam.Effect.DENY, principals: [new iam.AnyPrincipal()], actions, resources, conditions,
      }));
    const objects = bucket.arnForObjects("*");
    deny("RequireTls", ["s3:*"], [bucket.bucketArn, objects], { Bool: { "aws:SecureTransport": false } });
    deny("DenyAuditListingUntilAuthorized",
      ["s3:ListBucket", "s3:ListBucketVersions", "s3:ListBucketMultipartUploads"], [bucket.bucketArn]);
    const objectAccess = ["s3:GetObject*", "s3:PutObject"];
    const ancillaryAccess = ["s3:PutObjectTagging", "s3:PutObjectVersionTagging", "s3:RestoreObject",
      "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"];
    if (publishing === "false") {
      deny("DenyAuditObjectAccessUntilAuthorized", [...objectAccess, ...ancillaryAccess], [objects]);
    } else {
      const publisher = `arn:aws:iam::${this.account}:role/${deletionAuditPublisherRoleName}`;
      const chain = bucket.arnForObjects(deletionAuditObjectScope);
      deny("DenyAuditObjectAccessExceptPublisher", objectAccess, [objects],
        { ArnNotEquals: { "aws:PrincipalArn": publisher } });
      deny("DenyAuditAncillaryAccess", ancillaryAccess, [objects]);
      deny("RequirePublisherGatewayEndpoint", objectAccess, [objects],
        { StringNotEquals: { "aws:SourceVpce": publisherEndpoint } });
      deny("RequireNewAuditObject", ["s3:PutObject"], [chain],
        { StringNotEquals: { "s3:if-none-match": "*" } });
      deny("RequireAuditObjectKms", ["s3:PutObject"], [chain],
        { StringNotEquals: { "s3:x-amz-server-side-encryption": "aws:kms" } });
      deny("RequireAuditObjectKey", ["s3:PutObject"], [chain],
        { StringNotEquals: { "s3:x-amz-server-side-encryption-aws-kms-key-id": key.keyArn } });
    }
    deny("PreventEvidenceMutation", [
      "s3:DeleteObject*", "s3:BypassGovernanceRetention", "s3:PutObjectRetention", "s3:PutObjectLegalHold",
      "s3:PutObjectAcl", "s3:PutObjectVersionAcl", "s3:ReplicateObject", "s3:ReplicateDelete", "s3:ReplicateTags",
    ], [objects]);
    bucket.policy!.applyRemovalPolicy(RemovalPolicy.RETAIN);

    new CfnOutput(this, "EventAuditBucketName", { value: bucket.bucketName });
    new CfnOutput(this, "EventAuditStorageKeyArn", { value: key.keyArn });
    new CfnOutput(this, "EventAuditRetentionDays", { value: retentionDays });
  }
}
