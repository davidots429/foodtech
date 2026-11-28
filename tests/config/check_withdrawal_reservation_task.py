"""Verify that one manual reservation task cannot access credentials or other execution keys."""

import json
import sys
from collections import Counter
from pathlib import Path


def verify(path):
    template = json.loads(path.read_text())
    resources = template["Resources"]
    counts = Counter(item["Type"] for item in resources.values())
    counts.pop("AWS::CDK::Metadata", None)
    assert counts == {"AWS::IAM::Role": 2, "AWS::IAM::Policy": 2, "AWS::Logs::LogGroup": 1,
                      "AWS::ECS::TaskDefinition": 1}
    definition, = [item for item in resources.values() if item["Type"] == "AWS::ECS::TaskDefinition"]
    task = definition["Properties"]
    container, = task["ContainerDefinitions"]
    assert task["RequiresCompatibilities"] == ["FARGATE"]
    assert container["Image"] == "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai-gateway@sha256:" + "a" * 64
    assert container["EntryPoint"] == ["python", "-m", "foodtech_ai_gateway.withdrawal_reservation_worker"]
    assert container["ReadonlyRootFilesystem"] and not container["Privileged"] and container["User"] == "10001:10001"
    assert container["LinuxParameters"]["Capabilities"] == {"Drop": ["ALL"]}
    assert "PortMappings" not in container and "Secrets" not in container
    environment = {item["Name"]: item["Value"] for item in container["Environment"]}
    for key, parameter in (("SUBJECT", "TargetSubject"), ("REQUEST_ID", "TargetRequestId"),
                           ("EXECUTION_ID", "TargetExecutionId"), ("PERIOD", "TargetAccountingPeriod"),
                           ("PROVIDER", "TargetProvider")):
        assert environment["FOODTECH_EXTERNAL_DISPATCH_RECOVERY_" + key] == {"Ref": parameter}
        assert "Default" not in template["Parameters"][parameter]
    role_id = task["TaskRoleArn"]["Fn::GetAtt"][0]
    assert resources[role_id]["Properties"]["RoleName"] == "foodtech-external-dispatch-recovery-task-dev"
    policy_defs = {key: item["Properties"] for key, item in resources.items() if item["Type"] == "AWS::IAM::Policy"}
    assert set(definition["DependsOn"]) == set(policy_defs)
    policy, = [item["PolicyDocument"]["Statement"] for item in policy_defs.values()
               if item["Roles"] == [{"Ref": role_id}]]
    assert {item["Action"] for item in policy} == {
        "dynamodb:ConditionCheckItem", "dynamodb:GetItem", "dynamodb:UpdateItem",
        "dynamodb:DeleteItem", "kms:Decrypt", "sts:GetCallerIdentity",
    }
    updates = [item for item in policy if item["Action"] == "dynamodb:UpdateItem"]
    assert len(updates) == 2
    writes = [item for item in policy if item["Action"] in {"dynamodb:UpdateItem", "dynamodb:DeleteItem"}]
    expected = [[["EXEC#", {"Ref": "TargetExecutionId"}]],
                [["LIMIT#", {"Ref": "TargetAccountingPeriod"}, "#TENANT#", {"Ref": "TargetSubject"}],
                 ["LIMIT#", {"Ref": "TargetAccountingPeriod"}, "#PROVIDER#", {"Ref": "TargetProvider"}],
                 ["LIMIT#", {"Ref": "TargetAccountingPeriod"}, "#PROJECT#GLOBAL"]],
                [["ACTIVE#", {"Ref": "TargetSubject"}]]]
    for statement, expected_join in zip(writes, expected, strict=True):
        assert statement["Resource"].endswith(":table/foodtech-ai-execution-registry-dev")
        condition = statement["Condition"]
        assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
        assert condition["StringEquals"]["dynamodb:ReturnValues"] == "NONE"
        assert condition["Null"] == {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"}
        leading = condition["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]
        assert [item["Fn::Join"][1] for item in leading] == expected_join


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
