"""Check the optional dedicated synthetic source seeder's least-privilege boundary."""
import json
from pathlib import Path
import sys

path, operator, run = sys.argv[1:]
resources = json.loads(Path(path).read_text())["Resources"].values()
role, = [r["Properties"] for r in resources if r["Type"] == "AWS::IAM::Role"]
assert role["RoleName"] == f"foodtech-synrestore-{run}-seed"
assert role["PermissionsBoundary"] in role["ManagedPolicyArns"]
trust, = role["AssumeRolePolicyDocument"]["Statement"]
assert trust["Principal"] == {"AWS": operator} and trust["Action"] == "sts:AssumeRole"
policy, = [r["Properties"]["PolicyDocument"]["Statement"] for r in resources if r["Type"] == "AWS::IAM::ManagedPolicy"]
bucket = f"arn:aws:s3:::foodtech-rf-{run}-src-dev"
prefix = bucket + "/trial/restore-v1/"
account = operator.split(":")[4]
tables = {f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-synrestore-{run}-{kind}-src"
          for kind in ("billing-ledger", "identity-vault", "link-capsule")}
objects = {prefix + name for name in ("deleted.txt", "replaced.txt")}
def many(value):
    return value if isinstance(value, list) else [value]
grants = {frozenset(many(r["Action"])): r for r in policy}
assert len(grants) == len(policy) == 6
def resources_for(*actions):
    return set(many(grants[frozenset(actions)]["Resource"]))
assert resources_for("dynamodb:DescribeTable", "dynamodb:Scan") == tables
assert resources_for("dynamodb:PutItem") == tables
assert resources_for("s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:ListBucketVersions") == {bucket}
assert resources_for("s3:PutObject") == objects
assert resources_for("s3:DeleteObject") == {prefix + "deleted.txt"}
assert grants[frozenset(["dynamodb:PutItem"])]["Condition"] == {
    "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": [f"FIXTURE#{run}"]},
    "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}, "Null": {"dynamodb:LeadingKeys": "false"}}
key, = resources_for("kms:GenerateDataKey")
assert grants[frozenset(["s3:PutObject"])]["Condition"] == {"StringEquals": {
    "s3:x-amz-server-side-encryption": "aws:kms", "s3:x-amz-server-side-encryption-aws-kms-key-id": key}}
assert grants[frozenset(["kms:GenerateDataKey"])]["Condition"] == {"StringEquals": {
    "kms:ViaService": "s3.ap-southeast-2.amazonaws.com", "kms:EncryptionContext:aws:s3:arn": [prefix + "deleted.txt", prefix + "replaced.txt"]}}
print("Synthetic seeder permits only three fixture partitions, two exact S3 keys and one scoped encryption key.")
