"""Check the deployed task definition cannot reach the canonical deletion registry."""
import json
from pathlib import Path
import sys


template = json.loads(Path(sys.argv[1]).read_text())
resources = template["Resources"]
assert {resource["Type"] for resource in resources.values()} == {
    "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Logs::LogGroup",
    "AWS::ECS::TaskDefinition", "AWS::CDK::Metadata",
}
task = resources["ExpiryTask"]["Properties"]
worker_role = task["TaskRoleArn"]["Fn::GetAtt"][0]
execution_role = task["ExecutionRoleArn"]["Fn::GetAtt"][0]
assert worker_role != execution_role
container, = task["ContainerDefinitions"]
assert container["EntryPoint"] == ["python", "-m", "foodtech_business_api.withdrawal_expiry_worker"]
assert container["ReadonlyRootFilesystem"] is True and container["User"] == "10001:10001"
env = {row["Name"]: row["Value"] for row in container["Environment"]}
prefix = "FOODTECH_WITHDRAWAL_EXPIRY_"
assert env[prefix + "ENABLED"] == "false"
assert env[prefix + "ROLE_ID"] == {"Fn::GetAtt": [worker_role, "RoleId"]}
for field, parameter in {
    "SUBJECT": "SyntheticSubject", "REQUEST_ID": "SyntheticRequestId",
    "VAULT_ID": "SyntheticVaultId", "CAPSULE_LOCATOR": "SyntheticCapsuleLocator",
}.items():
    assert env[prefix + field] == {"Ref": parameter}
    assert template["Parameters"][parameter]["NoEcho"] is True
assert task["NetworkMode"] == "awsvpc" and task["RequiresCompatibilities"] == ["FARGATE"]

policies = {row["Properties"]["Roles"][0]["Ref"]: row["Properties"]["PolicyDocument"]["Statement"]
            for row in resources.values() if row["Type"] == "AWS::IAM::Policy"}
worker = policies[worker_role]
assert {row["Action"] for row in worker} == {
    "dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:PutItem", "kms:GenerateDataKey", "kms:Decrypt",
}
exact_keys = {
    "foodtech-auth-sessions-dev": {"Fn::Join": ["", ["USER#", {"Ref": "SyntheticSubject"}]]},
    "foodtech-identity-vault-dev": {"Ref": "SyntheticVaultId"},
    "foodtech-link-capsule-dev": {"Ref": "SyntheticCapsuleLocator"},
    "foodtech-deletion-registry-dev": {"Fn::Join": ["", ["SYNTHETIC_WITHDRAWAL#", {"Ref": "SyntheticRequestId"}]]},
}
for statement in worker:
    action, conditions = statement["Action"], statement["Condition"]
    if action.startswith("dynamodb:"):
        table = statement["Resource"].split("/")[-1]
        assert conditions["ForAllValues:StringEquals"]["dynamodb:LeadingKeys"] == [exact_keys[table]]
        assert conditions["Null"]["dynamodb:LeadingKeys"] == "false"
        if action == "dynamodb:PutItem":
            assert table == "foodtech-deletion-registry-dev"
            assert conditions["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
        else:
            assert table != "foodtech-deletion-registry-dev"
    elif action == "kms:Decrypt":
        assert statement["Resource"] != {"Ref": "DeletionLocatorKeyArn"}
        assert conditions["StringEquals"]["kms:ViaService"] == "dynamodb.ap-southeast-2.amazonaws.com"
    else:
        assert statement["Resource"] == {"Ref": "DeletionLocatorKeyArn"}
        assert conditions["StringEquals"]["kms:EncryptionContext:request_id"] == {"Ref": "SyntheticRequestId"}
assert all(not str(row["Action"]).startswith(("dynamodb:", "kms:")) for row in policies[execution_role])
