"""Compare synthetic S3-only mode with the existing common verifier template."""

import json
import sys
from pathlib import Path


def load(path):
    return json.loads(Path(path).read_bytes())["Resources"]


default, partial = map(load, sys.argv[1:])
assert set(default) == set(partial), "partial verification must not create new roles or other resources"


def actions(value):
    return {value} if isinstance(value, str) else set(value)


def only(resources, resource_type, predicate=lambda _: True):
    result, = [row["Properties"] for row in resources.values()
               if row["Type"] == resource_type and predicate(row["Properties"])]
    return result


old_task = only(default, "AWS::ECS::TaskDefinition")
new_task = only(partial, "AWS::ECS::TaskDefinition")
old_container, = old_task["ContainerDefinitions"]
new_container, = new_task["ContainerDefinitions"]
assert old_container["EntryPoint"] == ["python", "-m", "foodtech_business_api.s3_recovery_verification_worker"]
assert new_container["EntryPoint"] == ["python", "-m", "foodtech_business_api.s3_recovery_synthetic_verification_worker"]
new_container["EntryPoint"] = old_container["EntryPoint"]
assert new_task == old_task, "partial mode must retain the same role, image pin and runtime guardrails"


def verifier_policy(resources):
    entry = only(resources, "AWS::IAM::ManagedPolicy", lambda p: any(
        s.get("Sid") == "ReadThisBucketJournal" for s in p["PolicyDocument"]["Statement"]))
    return {s["Sid"]: s for s in entry["PolicyDocument"]["Statement"]}


base, scoped = verifier_policy(default), verifier_policy(partial)
protected = {"DescribeReviewedRestores", "ScanOnlyDedicatedSyntheticTables"}
assert protected <= base.keys() and not protected & scoped.keys()
assert {k: v for k, v in scoped.items() if v["Effect"] == "Allow"} == {
    k: v for k, v in base.items() if v["Effect"] == "Allow" and k not in protected}
assert actions(scoped["DenyEverythingExceptVerificationOperations"]["NotAction"]) == (
    actions(base["DenyEverythingExceptVerificationOperations"]["NotAction"]) -
    {"dynamodb:DescribeTable", "dynamodb:Scan"})
read_actions = {"dynamodb:GetItem", "dynamodb:Query"}
assert scoped["DenyReadsOutsideSyntheticJournal"]["NotResource"] == base["ReadThisBucketJournal"]["Resource"]
for name in ("DenyReadsOutsideSyntheticJournal", "DenyOtherSyntheticJournalPartitions",
             "DenyUnkeyedSyntheticJournalReads"):
    assert scoped[name]["Effect"] == "Deny"
    assert actions(scoped[name]["Action"]) == read_actions
assert scoped["DenyOtherSyntheticJournalPartitions"]["Condition"]["ForAnyValue:StringNotEquals"] == (
    base["ReadThisBucketJournal"]["Condition"]["ForAllValues:StringEquals"])
assert scoped["DenyUnkeyedSyntheticJournalReads"]["Condition"] == {"Null": {"dynamodb:LeadingKeys": "true"}}
