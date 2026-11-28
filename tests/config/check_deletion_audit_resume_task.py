"""Assert the opted-in audit resumption task has no always-on resources."""

import json
import sys
from pathlib import Path


def verify(path, outbox_enabled=False):
    resources = json.loads(path.read_text())["Resources"]
    assert {row["Type"] for row in resources.values()} == {
        "AWS::ECS::TaskDefinition", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Logs::LogGroup", "AWS::CDK::Metadata",
    }

    def name(kind):
        identifier, = [key for key, row in resources.items() if row["Type"] == kind]
        return identifier

    role_id = name("AWS::IAM::Role")
    policy_id = name("AWS::IAM::Policy")
    logs_id = name("AWS::Logs::LogGroup")
    policy = resources[policy_id]["Properties"]
    assert policy["Roles"] == [{"Ref": role_id}]
    statements = policy["PolicyDocument"]["Statement"]
    assert len(statements) == 3 and all(row["Effect"] == "Allow" for row in statements)
    assert statements[0]["Action"] == "ecr:GetAuthorizationToken" and statements[0]["Resource"] == "*"
    assert set(statements[1]["Action"]) == {"ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"}
    assert statements[1]["Resource"] == "arn:aws:ecr:ap-southeast-2:123456789012:repository/foodtech/maintenance-dev"
    assert set(statements[2]["Action"]) == {"logs:CreateLogStream", "logs:PutLogEvents"}
    assert statements[2]["Resource"] == {"Fn::Join": ["", [
        "arn:aws:logs:ap-southeast-2:123456789012:log-group:", {"Ref": logs_id}, ":log-stream:worker/worker/*",
    ]]}
    assert all(row["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2"}} for row in statements)
    group = resources[logs_id]
    assert group["DeletionPolicy"] == "Retain" and group["Properties"]["RetentionInDays"] == 7
    task = resources[name("AWS::ECS::TaskDefinition")]
    assert policy_id in task["DependsOn"]
    config = task["Properties"]
    role = "arn:aws:iam::123456789012:role/foodtech-deletion-audit-publisher-dev"
    assert config["RequiresCompatibilities"] == ["FARGATE"] and config["NetworkMode"] == "awsvpc"
    assert config["ExecutionRoleArn"] == {"Fn::GetAtt": [role_id, "Arn"]} and config["TaskRoleArn"] == role
    worker, = config["ContainerDefinitions"]
    assert worker["Image"] == "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:" + "a" * 64
    assert worker["EntryPoint"] == ["python", "-m", "foodtech_business_api.deletion_audit_resume_worker"]
    assert worker["ReadonlyRootFilesystem"] is True and worker["Privileged"] is False and worker["User"] == "10001:10001"
    assert worker["LinuxParameters"]["Capabilities"] == {"Drop": ["ALL"]}
    expected_env = {
        "FOODTECH_DELETION_AUDIT_RESUME_ENABLED": "true",
        "FOODTECH_DELETION_AUDIT_ROLE_ARN": role,
        "FOODTECH_DELETION_AUDIT_STORAGE_KEY_ARN": {"Ref": "AuditBucketKeyArn"},
    }
    if outbox_enabled:
        expected_env["FOODTECH_DELETION_AUDIT_OUTBOX_ENABLED"] = "true"
    assert {row["Name"]: row["Value"] for row in worker["Environment"]} == expected_env
    assert worker["LogConfiguration"]["Options"]["awslogs-group"] == {"Ref": logs_id}
    assert "Secrets" not in worker and "PortMappings" not in worker


if __name__ == "__main__":
    verify(Path(sys.argv[1]), sys.argv[2:] == ["--outbox"])
