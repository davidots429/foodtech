"""Reject unintended privileges or activation in the regular expiry template."""

import json
from pathlib import Path
import sys


template = json.loads(Path(sys.argv[1]).read_text())
resources = template["Resources"]
types = [resource["Type"] for resource in resources.values()]
assert types.count("AWS::ECS::TaskDefinition") == 1
assert types.count("AWS::IAM::Role") == types.count("AWS::IAM::Policy") == 2
assert set(types) <= {"AWS::CDK::Metadata", "AWS::ECS::TaskDefinition", "AWS::IAM::Role",
                      "AWS::IAM::Policy", "AWS::Logs::LogGroup"}
task, = (r["Properties"] for r in resources.values() if r["Type"] == "AWS::ECS::TaskDefinition")
container, = task["ContainerDefinitions"]
assert task["Family"] == "foodtech-withdrawal-due-dev" and task["NetworkMode"] == "awsvpc"
assert task["RequiresCompatibilities"] == ["FARGATE"]
assert task["TaskRoleArn"] != task["ExecutionRoleArn"]
assert container["EntryPoint"] == ["python", "-m", "foodtech_business_api.withdrawal_due_worker"]
assert container["Image"] == {"Ref": "ImageUri"} and container["ReadonlyRootFilesystem"] is True
assert template["Parameters"]["ImageUri"]["AllowedPattern"].endswith("/foodtech/maintenance-dev@sha256:[a-f0-9]{64}$")
assert container["User"] == "10001:10001" and container["Privileged"] is False
assert container["LinuxParameters"]["Capabilities"]["Drop"] == ["ALL"]
env = {item["Name"]: item["Value"] for item in container["Environment"]}
assert env["FOODTECH_WITHDRAWAL_DUE_ENABLED"] == "false"
assert env["FOODTECH_WITHDRAWAL_DUE_ROLE_ARN"] == task["TaskRoleArn"]
assert env["FOODTECH_WITHDRAWAL_DUE_ROLE_ID"]["Fn::GetAtt"][1] == "RoleId"
assert env["FOODTECH_WITHDRAWAL_DUE_LOCATOR_KEY_ARN"] == {"Ref": "DeletionLocatorKeyArn"}

worker_ref = task["TaskRoleArn"]["Fn::GetAtt"][0]
worker = resources[worker_ref]["Properties"]
assert worker["RoleName"] == "foodtech-withdrawal-due-task-dev"
trust, = worker["AssumeRolePolicyDocument"]["Statement"]
assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
assert trust["Condition"]["StringEquals"]["aws:SourceAccount"] == "573693340100"
policy, = (r["Properties"]["PolicyDocument"] for r in resources.values()
           if r["Type"] == "AWS::IAM::Policy" and r["Properties"]["Roles"] == [{"Ref": worker_ref}])
statements = policy["Statement"]
assert len(statements) == 13
assert {s["Action"] for s in statements} == {
    "dynamodb:GetItem", "dynamodb:Query", "dynamodb:UpdateItem", "kms:Decrypt", "kms:GenerateDataKey",
}
query, = (s for s in statements if s["Action"] == "dynamodb:Query")
assert query["Resource"].endswith("/foodtech-auth-sessions-dev/index/WithdrawalDue")
assert query["Condition"]["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
assert query["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == ["PENDING", "DELETING"]
for entry in statements:
    condition = entry["Condition"]
    assert condition["StringEquals"]["aws:RequestedRegion"] == "ap-southeast-2"
    if entry["Action"].startswith("dynamodb:"):
        assert condition["Null"]["dynamodb:LeadingKeys"] == condition["Null"]["dynamodb:Attributes"] == "false"
        assert "*" not in entry["Resource"]
    if entry["Action"] == "dynamodb:GetItem":
        assert condition["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
    if entry["Action"] == "dynamodb:UpdateItem":
        assert condition["StringEqualsIfExists"]["dynamodb:ReturnValues"] == "NONE"
        if condition["Null"].get("dynamodb:EnclosingOperation") == "true":
            assert entry["Resource"].endswith("/foodtech-auth-sessions-dev")
        else:
            assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
    if entry["Action"] == "kms:Decrypt":
        assert entry["Resource"] != {"Ref": "DeletionLocatorKeyArn"}
        assert condition["StringEquals"]["kms:ViaService"] == "dynamodb.ap-southeast-2.amazonaws.com"
registry, = (s for s in statements if s["Action"] == "dynamodb:UpdateItem" and
             s["Resource"].endswith("/foodtech-deletion-registry-dev"))
assert registry["Condition"]["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] == ["REGISTRY"]
assert set(registry["Condition"]["ForAllValues:StringEquals"]["dynamodb:Attributes"]) == {
    "pk", "sk", "request_id", "requested_at", "status", "encrypted_user_id",
    "encrypted_capsule_locator", "policy_version", "version",
}
locator, = (s for s in statements if s["Action"] == "kms:GenerateDataKey")
assert locator["Resource"] == {"Ref": "DeletionLocatorKeyArn"}
assert locator["Condition"]["StringEquals"]["kms:EncryptionContext:purpose"] == "DELETION_REGISTRY"
