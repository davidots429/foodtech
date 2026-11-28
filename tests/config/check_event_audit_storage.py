"""Verify the synthesized development audit evidence storage boundary."""
import json
import sys
from pathlib import Path


def verify(assembly):
    name = "FoodtechEventAuditStorage-dev"
    template = json.loads((assembly / f"{name}.template.json").read_text())
    resources = template["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::KMS::Key", "AWS::S3::Bucket", "AWS::S3::BucketPolicy", "AWS::CDK::Metadata",
    }
    key_id, = [key for key, row in resources.items() if row["Type"] == "AWS::KMS::Key"]
    bucket_id, = [key for key, row in resources.items() if row["Type"] == "AWS::S3::Bucket"]
    policy, = [row for row in resources.values() if row["Type"] == "AWS::S3::BucketPolicy"]
    for resource in (resources[key_id], resources[bucket_id], policy):
        assert resource["DeletionPolicy"] == resource["UpdateReplacePolicy"] == "Retain"
    assert resources[key_id]["Properties"]["EnableKeyRotation"] is True
    bucket = resources[bucket_id]["Properties"]
    assert bucket["BucketName"] == "foodtech-event-audit-123456789012-dev"
    assert bucket["VersioningConfiguration"] == {"Status": "Enabled"}
    assert bucket["OwnershipControls"] == {"Rules": [{"ObjectOwnership": "BucketOwnerEnforced"}]}
    assert len(bucket["PublicAccessBlockConfiguration"]) == 4
    assert all(bucket["PublicAccessBlockConfiguration"].values())
    assert bucket["BucketEncryption"] == {"ServerSideEncryptionConfiguration": [{
        "BucketKeyEnabled": False,
        "ServerSideEncryptionByDefault": {"KMSMasterKeyID": {"Fn::GetAtt": [key_id, "Arn"]},
                                         "SSEAlgorithm": "aws:kms"},
    }]}
    assert bucket["ObjectLockEnabled"] is True
    assert bucket["ObjectLockConfiguration"] == {"ObjectLockEnabled": "Enabled",
                                                "Rule": {"DefaultRetention": {"Days": 30, "Mode": "GOVERNANCE"}}}
    assert bucket["LifecycleConfiguration"]["Rules"] == [
        {"Id": "ExpireAuditEvidence", "Status": "Enabled", "ExpirationInDays": 30,
         "NoncurrentVersionExpiration": {"NoncurrentDays": 1}},
        {"Id": "ExpiredAuditDeleteMarkers", "Status": "Enabled", "ExpiredObjectDeleteMarker": True},
    ]
    statements = {row["Sid"]: row for row in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert all(row["Effect"] == "Deny" and row["Principal"] == {"AWS": "*"} for row in statements.values())
    assert statements["RequireTls"]["Condition"] == {"Bool": {"aws:SecureTransport": False}}
    assert "s3:ListBucketVersions" in statements["DenyAuditListingUntilAuthorized"]["Action"]
    assert {"s3:PutObject", "s3:GetObject*"} <= set(statements["DenyAuditObjectAccessUntilAuthorized"]["Action"])
    mutation = statements["PreventEvidenceMutation"]
    assert "Condition" not in mutation
    assert {"s3:DeleteObject*", "s3:BypassGovernanceRetention", "s3:PutObjectRetention",
            "s3:PutObjectLegalHold"} <= set(mutation["Action"])
    manifest = json.loads((assembly / "manifest.json").read_text())
    assert manifest["artifacts"][name]["properties"]["terminationProtection"] is True


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
