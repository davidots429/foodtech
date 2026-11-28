"""Check the manual source-access proof task and its narrow capability set."""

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
    assert set(definition["DependsOn"]) == {name for name, item in resources.items() if item["Type"] == "AWS::IAM::Policy"}
    task = definition["Properties"]
    worker, = task["ContainerDefinitions"]
    assert task["RequiresCompatibilities"] == ["FARGATE"] and task["NetworkMode"] == "awsvpc"
    assert worker["Image"] == "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:" + "a" * 64
    assert worker["EntryPoint"] == ["python", "-m", "foodtech_business_api.source_access_proof_worker"]
    assert worker["ReadonlyRootFilesystem"] and not worker["Privileged"] and worker["User"] == "10001:10001"
    assert worker["LinuxParameters"]["Capabilities"] == {"Drop": ["ALL"]}
    assert "PortMappings" not in worker

    proof_role_id = task["TaskRoleArn"]["Fn::GetAtt"][0]
    roles = [item["Properties"] for item in resources.values() if item["Type"] == "AWS::IAM::Role"]
    assert resources[proof_role_id]["Properties"]["RoleName"] == "foodtech-source-access-proof-task-dev"
    for role in roles:
        statement, = role["AssumeRolePolicyDocument"]["Statement"]
        assert statement["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
        assert statement["Condition"]["StringEquals"] == {"aws:SourceAccount": "123456789012"}
        assert not role.get("ManagedPolicyArns")
    policies = [item["Properties"] for item in resources.values() if item["Type"] == "AWS::IAM::Policy"]
    proof, = [policy["PolicyDocument"]["Statement"] for policy in policies if policy["Roles"] == [{"Ref": proof_role_id}]]
    execution, = [policy["PolicyDocument"]["Statement"] for policy in policies if policy["Roles"] != [{"Ref": proof_role_id}]]

    def actions(statements):
        return {action for statement in statements for action in
                ([statement["Action"]] if isinstance(statement["Action"], str) else statement["Action"])}

    assert actions(proof) == {"dynamodb:GetItem", "dynamodb:ConditionCheckItem", "dynamodb:PutItem",
                              "dynamodb:UpdateItem", "kms:Decrypt", "kms:GenerateDataKey", "sts:GetCallerIdentity"}
    assert actions(execution) == {"ecr:GetAuthorizationToken", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
                                 "ecr:BatchCheckLayerAvailability", "logs:CreateLogStream", "logs:PutLogEvents"}
    for action, prefix in (("dynamodb:UpdateItem", "REQ#"), ("dynamodb:PutItem", "DELETION_ATTESTATION#SOURCE_ACCESS#")):
        statement, = [statement for statement in proof if statement["Action"] == action]
        assert statement["Resource"].endswith(":table/foodtech-deletion-progress-dev")
        condition = statement["Condition"]
        assert condition["StringEquals"]["dynamodb:ReturnValues"] == "NONE"
        assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
        leading = condition["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"]
        assert leading in ({"Fn::Join": ["", [prefix, {"Ref": "TargetRequestId"}]]},
                           [{"Fn::Join": ["", [prefix, {"Ref": "TargetRequestId"}]]}])
        assert condition["Null"] == {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"}
    envelope, = [statement for statement in proof if "kms:GenerateDataKey" in statement["Action"]]
    assert envelope["Resource"] == {"Ref": "ProgressCheckpointKeyArn"}
    assert envelope["Condition"]["StringEquals"]["kms:EncryptionContext:request_id"] == {"Ref": "TargetRequestId"}
    assert envelope["Condition"]["StringLike"]["kms:EncryptionContext:domain"] == [
        "SOURCE_GRANT_INVENTORY", "SOURCE_GRANT_PAGE_*",
    ]
    log_group, = [item for item in resources.values() if item["Type"] == "AWS::Logs::LogGroup"]
    assert log_group["Properties"]["RetentionInDays"] == 7 and log_group["DeletionPolicy"] == "Retain"


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
