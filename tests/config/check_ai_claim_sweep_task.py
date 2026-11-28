"""Verify the single-run sweep task can only read expiry metadata and delete claims."""

import json
import re
import sys
from pathlib import Path


def verify(template, account):
    resources = template["Resources"]
    assert len([r for r in resources.values() if r["Type"] == "AWS::IAM::Role"]) == 2
    task, = [r["Properties"] for r in resources.values() if r["Type"] == "AWS::ECS::TaskDefinition"]
    assert not any(r["Type"] in {"AWS::ECS::Service", "AWS::Events::Rule", "AWS::Scheduler::Schedule"}
                   for r in resources.values())
    worker, _ = task["TaskRoleArn"]["Fn::GetAtt"]
    execution, _ = task["ExecutionRoleArn"]["Fn::GetAtt"]
    assert worker != execution
    policy, = [r["Properties"]["PolicyDocument"]["Statement"] for r in resources.values()
               if r["Type"] == "AWS::IAM::Policy" and {"Ref": worker} in r["Properties"]["Roles"]]
    statements = {statement["Action"]: statement for statement in policy}
    assert set(statements) == {"dynamodb:Query", "dynamodb:DeleteItem"}
    table = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-ai-claims-dev"
    query, delete = statements["dynamodb:Query"], statements["dynamodb:DeleteItem"]
    assert query["Resource"] == table + "/index/claim-expiry" and delete["Resource"] == table
    restrict = query["Condition"]["ForAllValues:StringEquals"]
    assert restrict["dynamodb:LeadingKeys"] == [f"EXPIRY#{index}" for index in range(8)]
    assert set(restrict["dynamodb:Attributes"]) == {
        "pk", "sk", "expiry_bucket", "attempt_id", "tenant_pseudonym", "expires_at"}
    assert delete["Condition"]["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
    assert delete["Condition"]["ForAllValues:StringLike"] == {"dynamodb:LeadingKeys": ["CLAIM#*"]}
    container, = task["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "SweepImageUri"} and container["ReadonlyRootFilesystem"]
    assert not {"Secrets", "PortMappings"}.intersection(container)
    environment = {item["Name"]: item["Value"] for item in container["Environment"]}
    assert environment == {
        "FOODTECH_SERVICE": "ai-claim-sweeper", "FOODTECH_STAGE": "dev",
        "FOODTECH_AI_CLAIM_SWEEP_ENABLED": "true", "FOODTECH_AI_CLAIM_TABLE": "foodtech-ai-claims-dev",
    }
    pattern = template["Parameters"]["SweepImageUri"]["AllowedPattern"]
    repository = f"{account}.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/ai-gateway"
    assert re.fullmatch(pattern, repository + "@sha256:" + "a" * 64)
    assert not re.fullmatch(pattern, repository + ":latest")


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
