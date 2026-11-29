"""Check the isolated, opt-in Task used to reconcile one expired local chat."""

import json
from pathlib import Path
import sys


def properties(template, resource_type):
    return [item["Properties"] for item in template["Resources"].values() if item["Type"] == resource_type]


def check(template):
    task, = properties(template, "AWS::ECS::TaskDefinition")
    container, = task["ContainerDefinitions"]
    group, = properties(template, "AWS::Logs::LogGroup")
    assert set(row["Type"] for row in template["Resources"].values()) <= {
        "AWS::ECS::TaskDefinition", "AWS::Logs::LogGroup", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::CDK::Metadata",
    }
    assert task["Family"] == "foodtech-withdrawal-chat-recovery-dev"
    assert task["RequiresCompatibilities"] == ["FARGATE"] and task["NetworkMode"] == "awsvpc"
    assert task["TaskRoleArn"] != task["ExecutionRoleArn"]
    assert container["EntryPoint"] == ["python", "-m", "foodtech_ai_gateway.withdrawal_chat_recovery"]
    assert "/foodtech/ai-gateway@sha256:" in container["Image"] and container["User"] == "10001:10001"
    assert container["ReadonlyRootFilesystem"] is True and container["Privileged"] is False
    assert group["LogGroupName"] == "/foodtech/dev/withdrawal-chat-recovery" and group["RetentionInDays"] == 7
    env = {item["Name"]: item["Value"] for item in container["Environment"]}
    assert set(env) == {
        "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ENABLED", "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ROLE_ARN",
        "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_MAX_SECONDS", "PYTHONDONTWRITEBYTECODE",
    }
    assert env["FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ENABLED"] == "false"
    assert env["FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ROLE_ARN"] == task["TaskRoleArn"]
    assert env["FOODTECH_WITHDRAWAL_CHAT_RECOVERY_MAX_SECONDS"] == "60"
    assert all(template["Parameters"][field]["NoEcho"] and "Default" not in template["Parameters"][field]
               for field in ("TargetSubject", "TargetExecutionId"))
    assert set(template["Outputs"]) == {"TaskDefinitionArn"}
    assert any(role.get("RoleName") == "foodtech-withdrawal-chat-recovery-task-dev"
               for role in properties(template, "AWS::IAM::Role"))

    policies = properties(template, "AWS::IAM::Policy")
    worker, = [policy["PolicyDocument"]["Statement"] for policy in policies
               if "dynamodb:" in str(policy["PolicyDocument"])]
    dynamo = [statement for statement in worker if statement["Action"].startswith("dynamodb:")]
    read = [item for item in dynamo if item["Action"] == "dynamodb:GetItem"]
    writes = [item for item in dynamo if item["Action"] in {"dynamodb:UpdateItem", "dynamodb:DeleteItem"}]
    locks = [item for item in dynamo if item["Action"] == "dynamodb:ConditionCheckItem"]
    assert len(read) == len(writes) == len(locks) == 2 and len(dynamo) == 6
    active = {"Fn::Join": ["", ["CHATACTIVE#", {"Ref": "TargetSubject"}]]}
    execution = {"Fn::Join": ["", ["CHATEXEC#", {"Ref": "TargetExecutionId"}]]}
    owner = {"Fn::Join": ["", ["USER#", {"Ref": "TargetSubject"}]]}
    def keys(item):
        return item["Condition"]["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]

    assert keys(read[0]) == [active] and keys(read[1]) == [execution]
    assert keys(next(item for item in writes if item["Action"] == "dynamodb:DeleteItem")) == [active]
    assert keys(next(item for item in writes if item["Action"] == "dynamodb:UpdateItem")) == [execution]
    assert {item["Resource"].rsplit("/", 1)[-1] for item in locks} == {
        "foodtech-auth-sessions-dev", "foodtech-deletion-registry-dev",
    }
    assert keys(next(item for item in locks if item["Resource"].endswith("/foodtech-auth-sessions-dev"))) == [owner]
    assert keys(next(item for item in locks if item["Resource"].endswith("/foodtech-deletion-registry-dev"))) == ["REGISTRY"]
    for item in dynamo:
        condition = item["Condition"]
        assert condition["Null"] == {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"}
        attr = condition["ForAllValues:StringEquals"]["dynamodb:Attributes"]
        assert "response_text" not in attr
        if item in writes:
            assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
        if item in writes + locks:
            assert condition["StringEquals"]["dynamodb:ReturnValues"] == "NONE"
        if item in read:
            assert condition["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
