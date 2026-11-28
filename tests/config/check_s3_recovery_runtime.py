"""Verify the synthesized S3 restore task stays manual and pins its input."""

import json
import sys
from pathlib import Path


def verify(path):
    resources = json.loads(path.read_text())["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::ECS::TaskDefinition", "AWS::Logs::LogGroup", "AWS::CDK::Metadata",
    }
    task, = [row["Properties"] for row in resources.values() if row["Type"] == "AWS::ECS::TaskDefinition"]
    assert task["RequiresCompatibilities"] == ["FARGATE"]
    assert task["NetworkMode"] == "awsvpc"
    assert task["TaskRoleArn"] == "arn:aws:iam::123456789012:role/foodtech-s3-recovery-task-dev"
    assert task["ExecutionRoleArn"] == "arn:aws:iam::123456789012:role/foodtech-s3-recovery-execution-dev"
    worker, = task["ContainerDefinitions"]
    assert worker["EntryPoint"] == ["python", "-m", "foodtech_business_api.s3_recovery_worker"]
    assert worker["Image"] == "123456789012.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/maintenance-dev@sha256:" + "a" * 64
    assert worker["User"] == "10001:10001" and worker["ReadonlyRootFilesystem"] and not worker["Privileged"]
    assert worker["LinuxParameters"]["Capabilities"]["Drop"] == ["ALL"]
    env = {item["Name"]: item["Value"] for item in worker["Environment"]}
    assert env["FOODTECH_S3_RECOVERY_ROLE_ARN"] == task["TaskRoleArn"]
    assert env["FOODTECH_S3_RECOVERY_PLAN_DIGEST"] == "b" * 64
    assert env["FOODTECH_S3_RECOVERY_RESTORE_AT"] == "2026-11-28T00:00:00Z"
    assert env["FOODTECH_S3_RECOVERY_SOURCE_BUCKET"] == "foodtech-synthetic-source"
    assert env["FOODTECH_S3_RECOVERY_RESTORED_BUCKET"] == "foodtech-synthetic-restore"
    assert env["FOODTECH_S3_RECOVERY_PREFIX"] == "sample/history/"
    group, = [row for row in resources.values() if row["Type"] == "AWS::Logs::LogGroup"]
    assert group["Properties"]["RetentionInDays"] == 7 and group["DeletionPolicy"] == "Retain"


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
