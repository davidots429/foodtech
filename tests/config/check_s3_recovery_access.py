"""Assert the synthesized restore roles separate data work from image and log access."""

import hashlib
import json
import sys
from pathlib import Path


def actions(statement):
    value = statement["Action"]
    return set(value if isinstance(value, list) else [value])


def verify(path):
    account, region = "123456789012", "ap-southeast-2"
    source, restored, prefix = "foodtech-synthetic-source", "foodtech-synthetic-restore", "sample/history/"
    restored_objects = f"arn:aws:s3:::{restored}/{prefix}*"
    table = f"arn:aws:dynamodb:{region}:{account}:table/foodtech-deletion-progress-dev"
    resources = json.loads(path.read_text())["Resources"]
    assert {resource["Type"] for resource in resources.values()} <= {
        "AWS::IAM::ManagedPolicy", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::CDK::Metadata",
    }
    roles = [resource["Properties"] for resource in resources.values() if resource["Type"] == "AWS::IAM::Role"]
    assert len(roles) == 2
    task = next(role for role in roles if role["RoleName"] == "foodtech-s3-recovery-task-dev")
    assert task["ManagedPolicyArns"] == [task["PermissionsBoundary"]]
    for role in roles:
        trust, = role["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
        assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == account

    boundary = resources[task["PermissionsBoundary"]["Ref"]]["Properties"]["PolicyDocument"]["Statement"]
    by_sid = {statement["Sid"]: statement for statement in boundary}
    source_vectors = f"arn:aws:s3:::{source}/{prefix}*"
    assert set(by_sid["ReadPinnedObjectVersions"]["Resource"]) == {source_vectors, restored_objects}
    assert by_sid["ListOnlyReviewedVersions"]["Condition"]["StringEquals"]["s3:prefix"] == prefix
    assert by_sid["WriteOnlyThisBucketJournal"]["Resource"] == table
    pk = "S3_RECOVERY#" + hashlib.sha256(json.dumps([account, restored], separators=(",", ":")).encode()).hexdigest()
    journal = by_sid["WriteOnlyThisBucketJournal"]["Condition"]
    assert journal["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [pk]
    assert journal["Null"]["dynamodb:LeadingKeys"] == "false"
    assert by_sid["EncryptMappingOnly"]["Condition"]["StringEquals"]["kms:EncryptionContext:journal"] == table
    assert actions(by_sid["EncryptMappingOnly"]) == {"kms:GenerateDataKey"}

    copy = by_sid["CopyOnlyReviewedSourceToEncryptedRestore"]
    assert copy["Resource"] == restored_objects
    assert copy["Condition"]["StringEquals"]["s3:x-amz-server-side-encryption-aws-kms-key-id"] == {"Ref": "RestoredKeyArn"}
    assert f"{source}/{prefix}*" in copy["Condition"]["StringLike"]["s3:x-amz-copy-source"]
    assert by_sid["NeverWriteOutsideRestore"]["NotResource"] == restored_objects
    assert by_sid["NeverPurgeVersions"]["Effect"] == "Deny"
    allowed = set().union(*(actions(item) for item in boundary if item["Effect"] == "Allow"))
    assert not {"s3:DeleteObjectVersion", "s3:PutBucketPolicy", "dynamodb:DeleteItem", "dynamodb:Scan"} & allowed

    agent, = [resource["Properties"]["PolicyDocument"]["Statement"] for resource in resources.values()
              if resource["Type"] == "AWS::IAM::Policy"]
    assert all(action.startswith(("ecr:", "logs:")) for item in agent for action in actions(item))


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
