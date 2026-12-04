"""Check that the opt-in, same-run receipt reader only sees bucket metadata."""
import json
from pathlib import Path
import sys


def resources(file, kind):
    return [row["Properties"] for row in json.loads(Path(file).read_text())["Resources"].values() if row["Type"] == kind]


task, target, operator, run = sys.argv[1:]
account = operator.split(":")[4]
role_name = f"foodtech-synrestore-{run}-receipt"
receipt = f"arn:aws:iam::{account}:role/{role_name}"
verifier = f"arn:aws:iam::{account}:role/foodtech-s3-recovery-verify-task-dev"
roles = resources(task, "AWS::IAM::Role")
metadata, = [row for row in roles if row.get("RoleName") == role_name]
assert len(roles) == 3 and metadata["PermissionsBoundary"] in metadata["ManagedPolicyArns"]
assert len(metadata["ManagedPolicyArns"]) == 1 and not metadata.get("Policies")
trust, = metadata["AssumeRolePolicyDocument"]["Statement"]
assert trust["Action"] == "sts:AssumeRole" and trust["Principal"] == {"AWS": operator}
policies = [row["PolicyDocument"]["Statement"] for row in resources(task, "AWS::IAM::ManagedPolicy")]
policy, = [items for items in policies if any(row.get("Sid") == "ReadOnlyFixtureBucketMetadata" for row in items)]
policy = {row["Sid"]: row for row in policy}
assert len(policy) == 3
actions = {"s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:ListBucketVersions"}
buckets = {f"arn:aws:s3:::foodtech-rf-{run}-{phase}-dev" for phase in ("src", "dst")}
allow = policy["ReadOnlyFixtureBucketMetadata"]
assert allow["Effect"] == "Allow" and set(allow["Action"]) == actions and set(allow["Resource"]) == buckets
assert allow["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2", "s3:ResourceAccount": account}}
outside = policy["DenyOtherBuckets"]
assert outside["Effect"] == "Deny" and set(outside["Action"]) == actions and set(outside["NotResource"]) == buckets
deny = policy["DenyEveryOtherOperation"]
assert deny["Effect"] == "Deny" and deny["Resource"] == "*" and set(deny["NotAction"]) == actions
bucket, = resources(target, "AWS::S3::BucketPolicy")
denies = {row.get("Sid"): row for row in bucket["PolicyDocument"]["Statement"]}
assert set(denies["OnlyVerifierListsVersions"]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]) == {receipt, verifier}
assert denies["OnlyVerifierReadsVersions"]["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": verifier}}
assert all(row["Effect"] == "Deny" for row in denies.values())
print("Opt-in receipt reader has exactly two whole-bucket metadata resources and cannot read content or delete.")
