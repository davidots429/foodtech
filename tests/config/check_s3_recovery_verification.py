"""Check the exact verifier IAM, isolated bucket and endpoint boundaries together."""
import hashlib
import json
import sys
from pathlib import Path


def resources(file, kind):
    return [row["Properties"] for row in json.loads(Path(file).read_text())["Resources"].values() if row["Type"] == kind]


def action_set(statements):
    return {action for statement in statements for action in as_list(statement.get("Action", []))}


def as_list(value):
    return value if isinstance(value, list) else [value]


task, bucket, network, *fixture = sys.argv[1:]
synthetic = bool(fixture)
allow_scans = {"dynamodb:Scan"} if synthetic else set()
roles = resources(task, "AWS::IAM::Role")
assert len(roles) == 2 and all(role["PermissionsBoundary"] in role["ManagedPolicyArns"] for role in roles)
for role in roles:
    trust, = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": "123456789012"},
        "ArnLike": {"aws:SourceArn": "arn:aws:ecs:ap-southeast-2:123456789012:*"}}
policies = [item["PolicyDocument"]["Statement"] for item in resources(task, "AWS::IAM::ManagedPolicy")]
reader, = [items for items in policies if "dynamodb:Query" in action_set(items)]
assert action_set(reader) == {"s3:GetBucketVersioning", "s3:ListBucketVersions", "s3:GetObjectVersion",
                             "dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:Query", "kms:Decrypt",
                             "sts:GetCallerIdentity"} | allow_scans
deny, = [item for item in reader if item["Effect"] == "Deny"]
assert set(deny["NotAction"]) == action_set(reader)
assert deny["Resource"] == "*"
worker, = resources(task, "AWS::ECS::TaskDefinition")
assert not resources(task, "AWS::ECS::Service") and not resources(task, "AWS::Events::Rule")
container, = worker["ContainerDefinitions"]
assert container["EntryPoint"] == ["python", "-m", "foodtech_business_api.s3_recovery_verification_worker"]
assert container["ReadonlyRootFilesystem"] and not container["Privileged"]
assert container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
assert container["User"] == "10001:10001" and "@sha256:" in container["Image"]
env = {row["Name"]: row["Value"] for row in container["Environment"]}
assert env["FOODTECH_S3_VERIFY_MAX_BYTES"] == "1048576"
raw = env["FOODTECH_S3_VERIFY_MANIFEST"]
assert env["FOODTECH_S3_VERIFY_MANIFEST_SHA256"] == hashlib.sha256(raw.encode()).hexdigest()
manifest = json.loads(raw)
objects = manifest["s3"]
assert set(manifest["tables"]) == {"identity_vault", "link_capsule", "billing_ledger"} | (
    set() if synthetic else {"auth", "prompts"})
assert manifest.get("synthetic_fixture") is (True if synthetic else None)
tables = {row["restored_arn"] for row in manifest["tables"].values()}
scope = {row["Sid"]: row for row in reader}
assert set(as_list(scope["DescribeReviewedRestores"]["Resource"])) == tables
journal = scope["ReadThisBucketJournal"]
assert journal["Condition"]["Null"] == {"dynamodb:LeadingKeys": "false"}
bucket_id = json.dumps([manifest["account"], objects["restored_bucket"]], separators=(",", ":")).encode()
journal_pk = "S3_RECOVERY#" + hashlib.sha256(bucket_id).hexdigest()
assert as_list(journal["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]) == [journal_pk]
assert scope["DecryptReviewedReplayMappings"]["Condition"]["StringEquals"]["kms:EncryptionContext:plan_digest"] == objects["replay_plan_digest"]
assert scope["DecryptReviewedReplayMappings"]["Condition"]["StringEquals"]["kms:EncryptionContext:attempt_id"] == objects["journal_attempt_id"]
assert scope["DecryptReviewedReplayMappings"]["Condition"]["Null"] == {"kms:EncryptionContext:index": "false", "kms:ViaService": "true"}
list_version = scope["ListWholeSyntheticInventory" if synthetic else "ListExactReviewedPrefix"]
reviewed_buckets = {f"arn:aws:s3:::{objects[name]}" for name in ("source_bucket", "restored_bucket")}
assert set(as_list(list_version["Resource"])) == reviewed_buckets
if synthetic:
    assert list_version["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2",
                                                        "s3:ResourceAccount": manifest["account"]}}
else:
    assert list_version["Condition"]["StringEquals"]["s3:prefix"] == objects["prefix"]
assert set(as_list(scope["ReadOnlyVersionedObjects"]["Resource"])) == {
    f"arn:aws:s3:::{objects[name]}/{objects['prefix']}*" for name in ("source_bucket", "restored_bucket")}

policy, = resources(bucket, "AWS::S3::BucketPolicy")
denies = {row.get("Sid"): row for row in policy["PolicyDocument"]["Statement"]}
task_arn = "arn:aws:iam::123456789012:role/foodtech-s3-recovery-verify-task-dev"
assert all(row["Effect"] == "Deny" for row in denies.values())
for sid in ("OnlyVerifierListsVersions", "OnlyVerifierReadsVersions"):
    assert denies[sid]["Condition"] == {"ArnNotEquals": {"aws:PrincipalArn": task_arn}}
if synthetic:
    assert "VerifierListsReviewedPrefixOnly" not in denies  # only the named verifier may list the whole fixture
else:
    assert denies["VerifierListsReviewedPrefixOnly"]["Condition"]["StringNotEquals"] == {"s3:prefix": objects["prefix"]}
for unconditional in ("BlockUnversionedReads", "BlockLatestReadsAndTags", "RestrictReplayWrites",
                      "PreventPurgeAndUntrackedMutation", "KeepVersioningAndRetentionStable"):
    assert "Condition" not in denies[unconditional]
assert "s3:DeleteObjectVersion" in denies["PreventPurgeAndUntrackedMutation"]["Action"]
bucket_props, = resources(bucket, "AWS::S3::Bucket")
assert bucket_props["VersioningConfiguration"]["Status"] == "Enabled"
assert all(bucket_props["PublicAccessBlockConfiguration"].values())

endpoints = resources(network, "AWS::EC2::VPCEndpoint")
assert len(endpoints) == 2
indexed = {entry.get("Sid"): entry for endpoint in endpoints for entry in endpoint["PolicyDocument"]["Statement"]}
assert len(indexed) == (7 if synthetic else 6)
for sid in ("VerifyBucketVersioning", "VerifyVersionList", "VerifyVersionReads", "VerifyRestoreOrigin", "VerifyBucketJournal"):
    assert indexed[sid]["Condition"]["StringEquals"]["aws:PrincipalArn"] == task_arn
assert set(as_list(indexed["VerifyVersionList"]["Resource"])) == reviewed_buckets
list_context = indexed["VerifyVersionList"]["Condition"]["StringEquals"]
assert list_context["aws:ResourceAccount"] == manifest["account"]
assert list_context.get("s3:prefix") == (None if synthetic else objects["prefix"])
assert set(as_list(indexed["VerifyRestoreOrigin"]["Resource"])) == tables
assert indexed["VerifyBucketJournal"]["Resource"] == journal["Resource"]
assert indexed["VerifyBucketJournal"]["Condition"]["ForAllValues:StringEquals"] == journal["Condition"]["ForAllValues:StringEquals"]
if synthetic:
    fixture_id = manifest["recovery_id"]
    account = manifest["account"]
    names = {purpose: f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-synrestore-{fixture_id}-{purpose.replace('_', '-')}"
             for purpose in manifest["tables"]}
    fixture_arns = {f"{stem}-{phase}" for stem in names.values() for phase in ("src", "dst")}
    assert set(scope["ScanOnlyDedicatedSyntheticTables"]["Resource"]) == fixture_arns
    assert set(indexed["VerifyExactSyntheticContents"]["Resource"]) == fixture_arns
    assert manifest["s3"]["source_bucket"] == f"foodtech-rf-{fixture_id}-src-dev"
    assert manifest["s3"]["restored_bucket"] == f"foodtech-rf-{fixture_id}-dst-dev"
    journal_name = f"foodtech-synrestore-{fixture_id}-journal"
    journal_arn = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/{journal_name}"
    assert journal["Resource"] == journal_arn
    assert scope["DecryptReviewedReplayMappings"]["Condition"]["StringEquals"]["kms:EncryptionContext:journal"] == journal_arn
    assert "DecryptProgressStorageViaDynamoDb" not in scope
    closed, seeded, access, replay, runtime = fixture
    runtime_task, = resources(runtime, "AWS::ECS::TaskDefinition")
    runtime_container, = runtime_task["ContainerDefinitions"]
    assert runtime_container["EntryPoint"] == ["python", "-m", "foodtech_business_api.s3_recovery_worker"]
    writer_vars = {row["Name"]: row["Value"] for row in runtime_container["Environment"]}
    for field, label in (("source_bucket", "SOURCE_BUCKET"), ("restored_bucket", "RESTORED_BUCKET"), ("prefix", "PREFIX")):
        assert writer_vars[f"FOODTECH_S3_RECOVERY_{label}"] == objects[field]
    assert set(writer_vars).isdisjoint({"FOODTECH_S3_RECOVERY_JOURNAL_ARN", "FOODTECH_S3_RECOVERY_JOURNAL_TABLE"})
    access_policies = [policy["PolicyDocument"]["Statement"] for policy in resources(access, "AWS::IAM::ManagedPolicy")]
    writer, = [p for p in access_policies if "dynamodb:UpdateItem" in action_set(p)]
    writer = {row["Sid"]: row for row in writer}
    assert writer["WriteOnlyThisBucketJournal"]["Resource"] == journal_arn
    assert writer["EncryptMappingOnly"]["Condition"]["StringEquals"]["kms:EncryptionContext:journal"] == journal_arn
    assert "UseOnlyProgressStorageKey" not in writer
    replay_dynamo, = [ep for ep in resources(replay, "AWS::EC2::VPCEndpoint") if action_set(
        ep["PolicyDocument"]["Statement"]) & {"dynamodb:PutItem"}]
    replay_write, = replay_dynamo["PolicyDocument"]["Statement"]
    assert replay_write["Resource"] == journal_arn
    assert set(replay_write["Action"]) == {"dynamodb:PutItem", "dynamodb:UpdateItem"}
    assert replay_write["Condition"]["ForAllValues:StringEquals"] == journal["Condition"]["ForAllValues:StringEquals"]
    for entry in (writer["WriteOnlyThisBucketJournal"], replay_write):
        assert entry["Condition"]["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
        assert "dynamodb:ReturnValues" not in entry["Condition"]["StringEquals"]
    for template, expected_mode in ((closed, "closed"), (seeded, "seed")):
        all_tables = resources(template, "AWS::DynamoDB::Table")
        journal_table, = [row for row in all_tables if row["TableName"] == journal_name]
        assert journal_table["BillingMode"] == "PAY_PER_REQUEST"
        assert "PointInTimeRecoverySpecification" not in journal_table
        assert journal_table.get("SSESpecification", {"SSEEnabled": False}) == {"SSEEnabled": False}
        sources = [row for row in all_tables if row is not journal_table]
        assert len(sources) == 3
        assert {item["TableName"] for item in sources} == {f"{name}-src".split(":table/")[1] for name in names.values()}
        for item in sources:
            assert item["BillingMode"] == "PAY_PER_REQUEST"
            assert item["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True, "RecoveryPeriodInDays": 7}
            assert "StreamSpecification" not in item
            policy = {row["Sid"]: row for row in item["ResourcePolicy"]["PolicyDocument"]["Statement"]}
            assert all(row["Effect"] == "Deny" for row in policy.values())
            assert "dynamodb:DeleteItem" in as_list(policy["NeverChangeFixtureRowsInPlace"]["Action"])
            assert as_list(policy["PutRequiresFixturePartition"]["Condition"]["ForAnyValue:StringNotEquals"]["dynamodb:LeadingKeys"]) == [f"FIXTURE#{fixture_id}"]
            assert policy["PutRequiresExplicitLeadingKey"]["Condition"]["Null"] == {"dynamodb:LeadingKeys": "true"}
            assert (policy["PutRequiresTheReviewedSeeder"].get("Condition") is None) == (expected_mode == "closed")
        assert not resources(template, "AWS::KMS::Key") and not resources(template, "AWS::IAM::Role")
        source, = resources(template, "AWS::S3::Bucket")
        assert source["BucketName"] == objects["source_bucket"]
        assert source["VersioningConfiguration"]["Status"] == "Enabled"
        bp, = resources(template, "AWS::S3::BucketPolicy")
        policy = {row.get("Sid"): row for row in bp["PolicyDocument"]["Statement"]}
        assert policy["OnlyReviewedCleanupRoleDeletesVersions"]["Action"] == "s3:DeleteObjectVersion"
        assert "Condition" not in policy["OnlyReviewedCleanupRoleDeletesVersions"]
        assert not resources(template, "AWS::IAM::ManagedPolicy")
        assert (policy["SyntheticObjectWritesRequireReviewedSeeder"].get("Condition") is None) == (expected_mode == "closed")
else:
    assert journal["Resource"].endswith(":table/foodtech-deletion-progress-dev")
    assert "DecryptProgressStorageViaDynamoDb" in scope
    assert "dynamodb:Scan" not in action_set(indexed.values())
assert "s3:PutObject" not in action_set(indexed.values())
print("Dedicated S3 recovery verifier task, role boundary, bucket phase and private endpoints match.")
