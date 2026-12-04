"""Validate the two cleanup-only templates against the exact version receipt fixture."""
import json
from pathlib import Path
import sys


def load_resources(path):
    raw = json.loads(Path(path).read_text())["Resources"]
    bindings = {key: res["Properties"]["BucketName"] for key, res in raw.items() if res["Type"] == "AWS::S3::Bucket"}
    def substitute(value):
        if isinstance(value, list):
            return [substitute(item) for item in value]
        if not isinstance(value, dict):
            return value
        if set(value) == {"Fn::Join"}:
            delimiter, parts = value["Fn::Join"]
            parts = substitute(parts)
            if all(isinstance(part, str) for part in parts):
                return delimiter.join(parts)
        if set(value) == {"Fn::GetAtt"}:
            logical_id, attribute = value["Fn::GetAtt"]
            if logical_id in bindings and attribute == "Arn":
                return f"arn:aws:s3:::{bindings[logical_id]}"
        if set(value) == {"Ref"} and value["Ref"] in bindings:
            return bindings[value["Ref"]]
        if value == {"Ref": "AWS::Partition"}:
            return "aws"
        return {key: substitute(val) for key, val in value.items()}
    return list(substitute(raw).values())


def only(rows, kind):
    row, = [res for res in rows if res["Type"] == kind]
    return row


src, dst, inventory = sys.argv[1:]
versions = json.loads(inventory)
account = "123456789012"
role_name = "foodtech-synrestore-6a3302b5-e5a3-4c36-8d4e-635a7ed9676c-clean"
role_arn = f"arn:aws:iam::{account}:role/{role_name}"
source = load_resources(src)
target = load_resources(dst)
all_objects = {}
live_policy = {}
for rows in (source, target):
    bucket_def = only(rows, "AWS::S3::Bucket")
    bucket = bucket_def["Properties"]["BucketName"]
    assert bucket in versions and bucket_def["DeletionPolicy"] == "Delete"
    assert all(bucket_def["Properties"]["PublicAccessBlockConfiguration"].values())
    policy = only(rows, "AWS::S3::BucketPolicy")
    assert policy["DeletionPolicy"] == "Retain"
    live_policy[bucket] = policy["Properties"]["PolicyDocument"]
    statements = {rec.get("Sid"): rec for rec in policy["Properties"]["PolicyDocument"]["Statement"]}
    main_purge = statements["OnlyReviewedCleanupRoleDeletesVersions"]
    assert main_purge["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": role_arn}}
    assert main_purge["Effect"] == "Deny"
    key_versions = {}
    for row in versions[bucket]:
        key_versions.setdefault(row["key"], set()).add(row["version_id"])
    sid_for_key = {"replaced.txt": "PinReplacedVersions", "deleted.txt": "PinDeletedVersions"}
    for key, ids in key_versions.items():
        sid = sid_for_key[key.split("/")[-1]]
        entry = statements[sid]
        resource = f"arn:aws:s3:::{bucket}/{key}"
        assert entry["Resource"] == resource and entry["Effect"] == "Deny"
        assert entry["Action"] == "s3:DeleteObjectVersion"
        assert set(entry["Condition"]["StringNotEquals"]["s3:versionid"]) == ids
        all_objects[resource] = ids
    deny_other_versions = statements["DenyUnreviewedVersionIds"]
    assert set(deny_other_versions["Condition"]["StringNotEquals"]["s3:versionid"]) == set().union(*key_versions.values())
    assert all(rec["Effect"] == "Deny" for rec in statements.values())
    deny_write = "SyntheticObjectWritesRequireReviewedSeeder" if rows is source else "RestrictReplayWrites"
    assert "Condition" not in statements[deny_write]
    assert not [res for res in rows if res["Type"] in ("AWS::Lambda::Function", "AWS::ECS::TaskDefinition")]

role = only(source, "AWS::IAM::Role")["Properties"]
assert role["RoleName"] == role_name and role["PermissionsBoundary"] in role["ManagedPolicyArns"]
trust, = role["AssumeRolePolicyDocument"]["Statement"]
assert trust["Principal"] == {"AWS": f"arn:aws:iam::{account}:role/local-reviewed-cleaner"}
policy = only(source, "AWS::IAM::ManagedPolicy")["Properties"]["PolicyDocument"]["Statement"]
read_actions = {"s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:GetBucketPolicy", "s3:GetLifecycleConfiguration",
                "s3:GetReplicationConfiguration", "s3:ListBucketVersions"}
delete = {s["Resource"]: set(s["Condition"]["StringEquals"]["s3:versionid"])
          for s in policy if s["Action"] == "s3:DeleteObjectVersion"}
assert delete == all_objects
assert {s["Resource"] for s in policy if isinstance(s["Action"], list) and set(s["Action"]) == read_actions} == {
    f"arn:aws:s3:::{bucket}" for bucket in versions}
assert len(policy) == 6 and not [res for res in target if res["Type"] == "AWS::IAM::Role"]
# Exercise the real cleanup module against the resolved policies from the CDK templates.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/business-api/src"))
from foodtech_business_api.synthetic_restore_cleanup import execute_cleanup, freeze_cleanup_receipts

name = next(bucket for bucket in versions if bucket.endswith("-src-dev"))
run = name.removeprefix("foodtech-rf-").removesuffix("-src-dev")
source_name, target_name = f"foodtech-rf-{run}-src-dev", f"foodtech-rf-{run}-dst-dev"
manifest = {"schema": 1, "account": account, "run": run, "region": "ap-southeast-2",
            "source_bucket": source_name, "restored_bucket": target_name,
            "source_receipts": versions[source_name], "restored_receipts": versions[target_name]}

class LocalBucketControl:
    rows = {name: list(items) for name, items in versions.items()}
    deletions = []
    def get_bucket_location(self, *, Bucket, ExpectedBucketOwner):
        assert ExpectedBucketOwner == account and Bucket in versions
        return {"LocationConstraint": manifest["region"]}
    def get_bucket_versioning(self, *, Bucket, ExpectedBucketOwner):
        assert ExpectedBucketOwner == account and Bucket in versions
        return {"Status": "Enabled"}
    def list_object_versions(self, *, Bucket, ExpectedBucketOwner, MaxKeys):
        assert ExpectedBucketOwner == account and MaxKeys == 10
        return {"Name": Bucket, "IsTruncated": False,
                **{kind: [{"Key": obj["key"], "VersionId": obj["version_id"]} for obj in self.rows[Bucket]
                          if obj["delete_marker"] == marker]
                   for kind, marker in (("Versions", False), ("DeleteMarkers", True))}}
    def get_bucket_policy(self, *, Bucket, ExpectedBucketOwner):
        assert ExpectedBucketOwner == account
        return {"Policy": json.dumps(live_policy[Bucket])}
    @staticmethod
    def _absent(code, owner):
        assert owner == account
        class NotFound(Exception):
            response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 404}}
        raise NotFound(code)

    def get_bucket_lifecycle_configuration(self, *, Bucket, ExpectedBucketOwner):
        self._absent("NoSuchLifecycleConfiguration", ExpectedBucketOwner)

    def get_bucket_replication(self, *, Bucket, ExpectedBucketOwner):
        self._absent("ReplicationConfigurationNotFoundError", ExpectedBucketOwner)

    def delete_object(self, *, Bucket, Key, VersionId, ExpectedBucketOwner):
        assert ExpectedBucketOwner == account and VersionId in all_objects[f"arn:aws:s3:::{Bucket}/{Key}"]
        item, = [obj for obj in self.rows[Bucket] if (obj["key"], obj["version_id"]) == (Key, VersionId)]
        self.rows[Bucket].remove(item)
        self.deletions.append(item["delete_marker"])
        return {"VersionId": VersionId, "DeleteMarker": item["delete_marker"]}

local = LocalBucketControl()
approved = freeze_cleanup_receipts(manifest)
assert execute_cleanup(local, manifest, approved_digest=approved) == 9
assert local.deletions == [False] * 7 + [True] * 2
assert execute_cleanup(local, manifest, approved_digest=approved) == 0
print("Both synthesized cleanup policies and the Python executor agree on all 9 allowed receipts.")
