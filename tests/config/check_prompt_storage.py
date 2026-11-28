"""Verify synthesized lifecycle, encryption and closed prompt storage boundaries."""

import json
import sys
from pathlib import Path


def verify(path):
    template = json.loads(path.read_text(encoding="utf-8"))
    assembly = json.loads(path.with_name("manifest.json").read_text(encoding="utf-8"))
    assert assembly["artifacts"]["FoodtechPromptStorage-dev"]["properties"]["terminationProtection"] is True
    resources = template["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::S3::Bucket", "AWS::S3::BucketPolicy", "AWS::KMS::Key", "AWS::CDK::Metadata",
    }
    bucket_id, = (key for key, row in resources.items() if row["Type"] == "AWS::S3::Bucket")
    key_id, = (key for key, row in resources.items() if row["Type"] == "AWS::KMS::Key")
    policy, = (row for row in resources.values() if row["Type"] == "AWS::S3::BucketPolicy")
    for row in (resources[bucket_id], resources[key_id], policy):
        assert row["DeletionPolicy"] == row["UpdateReplacePolicy"] == "Retain"
    assert resources[key_id]["Properties"]["EnableKeyRotation"] is True
    props = resources[bucket_id]["Properties"]
    assert props["BucketName"] == "foodtech-prompts-123456789012-dev"
    assert props["VersioningConfiguration"] == {"Status": "Enabled"}
    assert all(props["PublicAccessBlockConfiguration"].values())
    assert props["OwnershipControls"] == {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    assert props["BucketEncryption"]["ServerSideEncryptionConfiguration"] == [{
        "BucketKeyEnabled": False, "ServerSideEncryptionByDefault": {
            "SSEAlgorithm": "aws:kms", "KMSMasterKeyID": {"Fn::GetAtt": [key_id, "Arn"]},
        },
    }]
    rules = {row["Id"]: row for row in props["LifecycleConfiguration"]["Rules"]}
    assert rules == {
        "PromptVersionRetention": {"Id": "PromptVersionRetention", "Status": "Enabled",
                                   "ExpirationInDays": 90, "NoncurrentVersionExpiration": {"NoncurrentDays": 7}},
        "ExpiredPromptDeleteMarkers": {"Id": "ExpiredPromptDeleteMarkers", "Status": "Enabled",
                                       "ExpiredObjectDeleteMarker": True},
    }
    assert not {"ObjectLockEnabled", "ObjectLockConfiguration", "ReplicationConfiguration"} & props.keys()
    statements = {row.get("Sid"): row for row in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert set(statements) == {"RequireTls", "DenyPromptListingUntilAuthorized", "DenyPromptObjectAccessUntilAuthorized"}
    arn = {"Fn::GetAtt": [bucket_id, "Arn"]}
    objects = {"Fn::Join": ["", [arn, "/*"]]}
    assert all(row["Effect"] == "Deny" and row["Principal"] == {"AWS": "*"} for row in statements.values())
    tls = statements["RequireTls"]
    assert tls["Condition"] == {"Bool": {"aws:SecureTransport": False}}
    assert tls["Action"] == "s3:*" and tls["Resource"] == [arn, objects]
    listing = statements["DenyPromptListingUntilAuthorized"]
    access = statements["DenyPromptObjectAccessUntilAuthorized"]
    assert "Condition" not in listing and listing["Resource"] == arn
    assert set(listing["Action"]) == {"s3:ListBucket", "s3:ListBucketVersions", "s3:ListBucketMultipartUploads"}
    assert "Condition" not in access and access["Resource"] == objects
    assert {"s3:GetObject*", "s3:PutObject*", "s3:DeleteObject*", "s3:ReplicateObject"} <= set(access["Action"])


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
