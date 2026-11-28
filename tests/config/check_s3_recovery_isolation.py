"""Verify the isolated restoration bucket's two write states."""

import json
import sys
from pathlib import Path


def verify(path, mode):
    template = json.loads(path.read_text())
    resources = template["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::S3::Bucket", "AWS::S3::BucketPolicy", "AWS::CDK::Metadata",
    }
    bucket, = [row for row in resources.values() if row["Type"] == "AWS::S3::Bucket"]
    policy, = [row for row in resources.values() if row["Type"] == "AWS::S3::BucketPolicy"]
    assert bucket["DeletionPolicy"] == policy["DeletionPolicy"] == "Retain"
    config = bucket["Properties"]
    assert config["BucketName"] == "foodtech-synthetic-restore"
    assert config["VersioningConfiguration"] == {"Status": "Enabled"}
    assert config["OwnershipControls"] == {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    assert len(config["PublicAccessBlockConfiguration"]) == 4 and all(config["PublicAccessBlockConfiguration"].values())
    assert "LifecycleConfiguration" not in config and "ReplicationConfiguration" not in config
    encryption, = config["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    assert encryption["ServerSideEncryptionByDefault"] == {
        "SSEAlgorithm": "aws:kms",
        "KMSMasterKeyID": "arn:aws:kms:ap-southeast-2:123456789012:key/22222222-2222-2222-2222-222222222222",
    }

    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    assert all(statement["Effect"] == "Deny" and statement["Principal"] == {"AWS": "*"} for statement in statements)
    by_sid = {item.get("Sid"): item for item in statements}
    role = {"ArnNotEquals": {"aws:PrincipalArn": "arn:aws:iam::123456789012:role/foodtech-s3-recovery-task-dev"}}
    assert by_sid["OnlyRestorerListsObjects"]["Condition"] == role
    assert by_sid["OnlyRestorerReadsObjects"]["Condition"] == role
    assert by_sid["RestrictReplayWrites"].get("Condition") == (role if mode == "true" else None)
    assert set(by_sid["RestrictReplayWrites"]["Action"]) == {"s3:PutObject", "s3:DeleteObject", "s3:PutObjectTagging"}
    assert "s3:DeleteObjectVersion" in by_sid["PreventPurgeAndUntrackedMutation"]["Action"]
    assert set(by_sid["KeepVersioningAndRetentionStable"]["Action"]) == {
        "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutReplicationConfiguration",
    }
    assert any(item.get("Condition") == {"Bool": {"aws:SecureTransport": "false"}} for item in statements)
    assert template["Outputs"]["ReplayWritesEnabled"]["Value"] == mode


if __name__ == "__main__":
    verify(Path(sys.argv[1]), sys.argv[2])
