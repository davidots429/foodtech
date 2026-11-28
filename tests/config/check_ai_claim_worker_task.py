"""Verify the manual external AI worker task and its execution-role boundary."""

import json
import re
import sys
from pathlib import Path


def verify(template, account):
    resources = template["Resources"]
    by_type = {
        kind: [(name, resource) for name, resource in resources.items() if resource["Type"] == kind]
        for kind in {resource["Type"] for resource in resources.values()}
    }
    assert set(by_type) - {"AWS::CDK::Metadata"} == {
        "AWS::ECS::TaskDefinition", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Logs::LogGroup",
    }
    (_, task), = by_type["AWS::ECS::TaskDefinition"]
    roles = dict(by_type["AWS::IAM::Role"])
    assert len(roles) == 2
    worker_id, = [name for name, item in roles.items()
                  if item["Properties"].get("RoleName") == "foodtech-ai-claim-worker-task-dev"]
    role_id, = roles.keys() - {worker_id}
    policies = {item["Properties"]["Roles"][0]["Ref"]: (name, item["Properties"]["PolicyDocument"]["Statement"])
                for name, item in by_type["AWS::IAM::Policy"]}
    assert policies.keys() == roles.keys()
    policy_id, execution_policy = policies[role_id]
    worker_policy_id, worker_policy = policies[worker_id]
    (log_id, log), = by_type["AWS::Logs::LogGroup"]
    params = template["Parameters"]
    image = params["WorkerImageUri"]["AllowedPattern"]
    registry = f"{account}.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai-gateway"
    assert re.fullmatch(image, f"{registry}@sha256:{'a' * 64}")
    assert not re.fullmatch(image, f"{registry}:latest")
    assert not re.fullmatch(image, f"{registry}-other@sha256:{'a' * 64}")
    for name in ("WorkerImageUri", "ClaimEnvelopeKeyArn", "CredentialVaultKeyArn"):
        assert "Default" not in params[name]
    assert template["Rules"]["DistinctApplicationKeys"]["Assertions"][0]["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "ClaimEnvelopeKeyArn"}, {"Ref": "CredentialVaultKeyArn"}]}],
    }

    props = task["Properties"]
    assert props["RequiresCompatibilities"] == ["FARGATE"] and props["NetworkMode"] == "awsvpc"
    assert props["TaskRoleArn"] == {"Fn::GetAtt": [worker_id, "Arn"]}
    assert props["ExecutionRoleArn"] == {"Fn::GetAtt": [role_id, "Arn"]}
    assert {policy_id, worker_policy_id} <= set(task["DependsOn"])
    container, = props["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "WorkerImageUri"}
    assert container["ReadonlyRootFilesystem"] and not container["Privileged"]
    assert container["User"] == "10001:10001" and container["LinuxParameters"]["Capabilities"]["Drop"] == ["ALL"]
    assert not set(container) & {"PortMappings", "Secrets", "Command", "EntryPoint"}
    settings = {value["Name"]: value["Value"] for value in container["Environment"]}
    assert settings["FOODTECH_SERVICE"] == "ai-claim-worker"
    assert settings["FOODTECH_AI_CLAIM_WORKER_ENABLED"] == settings["FOODTECH_EXTERNAL_EXECUTION_ENABLED"] == "true"
    assert settings["FOODTECH_AI_CLAIM_QUEUE_URL"] == f"https://sqs.ap-southeast-2.amazonaws.com/{account}/foodtech-ai-claims-dev"
    assert settings["FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN"] == {"Ref": "ClaimEnvelopeKeyArn"}
    assert settings["FOODTECH_CREDENTIAL_KMS_KEY_ARNS"] == {"Ref": "CredentialVaultKeyArn"}
    assert not any("PSEUDONYM" in name for name in settings)
    assert log["DeletionPolicy"] == "Retain" and log["Properties"]["RetentionInDays"] == 7

    for role in roles.values():
        trust, = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
        assert trust["Condition"] == {
            "StringEquals": {"aws:SourceAccount": account},
            "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:ap-southeast-2:{account}:*"},
        }
    for statement in execution_policy:
        assert statement["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2"}}
    statements = {tuple(actions(item)): item["Resource"] for item in execution_policy}
    assert statements[("ecr:GetAuthorizationToken",)] == "*"
    assert statements[("ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer")] == (
        f"arn:aws:ecr:ap-southeast-2:{account}:repository/foodtech/ai-gateway"
    )
    assert statements[("logs:CreateLogStream", "logs:PutLogEvents")] == {
        "Fn::Join": ["", [f"arn:aws:logs:ap-southeast-2:{account}:log-group:",
                          {"Ref": log_id}, ":log-stream:worker/claim/*"]],
    }
    assert len(statements) == 3

    table = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/"
    assert len(worker_policy) == 13
    queue, = [item for item in worker_policy if any(a.startswith("sqs:") for a in actions(item))]
    assert set(actions(queue)) == {"sqs:ReceiveMessage", "sqs:DeleteMessage"}
    assert queue["Resource"] == f"arn:aws:sqs:ap-southeast-2:{account}:foodtech-ai-claims-dev"
    for statement in worker_policy:
        assert statement["Effect"] == "Allow"
        assert statement["Condition"]["StringEquals"]["aws:RequestedRegion"] == "ap-southeast-2"
        assert statement["Resource"] != "*"
    for table_name, expected in (
        ("foodtech-ai-claims-dev", {"dynamodb:GetItem", "dynamodb:DeleteItem"}),
        ("foodtech-ai-credential-vault-dev", {"dynamodb:GetItem"}),
        ("foodtech-auth-sessions-dev", {"dynamodb:ConditionCheckItem"}),
        ("foodtech-ai-execution-registry-dev", {"dynamodb:GetItem", "dynamodb:ConditionCheckItem",
                                              "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"}),
    ):
        matching = [item for item in worker_policy if item["Resource"] == table + table_name]
        assert {action for item in matching for action in actions(item)} == expected
        for item in matching:
            condition = item["Condition"]
            assert condition["Null"]["dynamodb:LeadingKeys"] == "false"
            prefixes = condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
            assert prefixes and all("#" in prefix for prefix in prefixes)
            if actions(item) != ["dynamodb:GetItem"]:
                assert condition["StringEqualsIfExists"]["dynamodb:ReturnValues"] == "NONE"
                if table_name != "foodtech-ai-claims-dev" and actions(item) != ["dynamodb:ConditionCheckItem"]:
                    assert condition["ForAnyValue:StringEquals"]["dynamodb:EnclosingOperation"] == ["TransactWriteItems"]
                else:
                    assert "ForAnyValue:StringEquals" not in condition
    for resource, purpose in (
        ("ClaimEnvelopeKeyArn", "AI_CLAIM_CHECK"), ("CredentialVaultKeyArn", "EXTERNAL_AI_CREDENTIAL"),
    ):
        statement, = [item for item in worker_policy if item["Resource"] == {"Ref": resource}]
        assert actions(statement) == ["kms:Decrypt"]
        assert statement["Condition"]["StringEquals"] == {
            "aws:RequestedRegion": "ap-southeast-2", "kms:EncryptionContext:purpose": purpose,
            "kms:EncryptionContext:environment": "dev", "kms:EncryptionContext:schema_version": "1",
        }


def actions(statement):
    value = statement["Action"]
    return value if isinstance(value, list) else [value]


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
