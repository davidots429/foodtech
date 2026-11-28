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
    (role_id, role), = by_type["AWS::IAM::Role"]
    (policy_id, policy), = by_type["AWS::IAM::Policy"]
    (log_id, log), = by_type["AWS::Logs::LogGroup"]
    params = template["Parameters"]
    image = params["WorkerImageUri"]["AllowedPattern"]
    registry = f"{account}.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai-gateway"
    assert re.fullmatch(image, f"{registry}@sha256:{'a' * 64}")
    assert not re.fullmatch(image, f"{registry}:latest")
    assert not re.fullmatch(image, f"{registry}-other@sha256:{'a' * 64}")
    for name in ("WorkerImageUri", "WorkerTaskRoleArn", "ClaimEnvelopeKeyArn", "CredentialVaultKeyArn"):
        assert "Default" not in params[name]
    assert re.fullmatch(params["WorkerTaskRoleArn"]["AllowedPattern"],
                        f"arn:aws:iam::{account}:role/foodtech-ai-claim-worker-task-dev")
    assert template["Rules"]["DistinctApplicationKeys"]["Assertions"][0]["Assert"] == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "ClaimEnvelopeKeyArn"}, {"Ref": "CredentialVaultKeyArn"}]}],
    }

    props = task["Properties"]
    assert props["RequiresCompatibilities"] == ["FARGATE"] and props["NetworkMode"] == "awsvpc"
    assert props["TaskRoleArn"] == {"Ref": "WorkerTaskRoleArn"}
    assert props["ExecutionRoleArn"] == {"Fn::GetAtt": [role_id, "Arn"]}
    assert policy_id in task["DependsOn"]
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

    trust, = role["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {
        "StringEquals": {"aws:SourceAccount": account},
        "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:ap-southeast-2:{account}:*"},
    }
    for statement in policy["Properties"]["PolicyDocument"]["Statement"]:
        assert statement["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2"}}
    statements = {tuple(item["Action"] if isinstance(item["Action"], list) else [item["Action"]]): item["Resource"]
                  for item in policy["Properties"]["PolicyDocument"]["Statement"]}
    assert statements[("ecr:GetAuthorizationToken",)] == "*"
    assert statements[("ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer")] == (
        f"arn:aws:ecr:ap-southeast-2:{account}:repository/foodtech/ai-gateway"
    )
    assert statements[("logs:CreateLogStream", "logs:PutLogEvents")] == {
        "Fn::Join": ["", [f"arn:aws:logs:ap-southeast-2:{account}:log-group:",
                          {"Ref": log_id}, ":log-stream:worker/claim/*"]],
    }
    assert len(statements) == 3


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
