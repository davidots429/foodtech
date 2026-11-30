"""Check the dedicated role against the identity linkage API contract."""
import json
from pathlib import Path
import sys


def check(template):
    roles = {name: value["Properties"] for name, value in template["Resources"].items()
             if value["Type"] == "AWS::IAM::Role"}
    role_id, role = next(iter(roles.items()))
    assert len(roles) == 1
    assert role["RoleName"] == "foodtech-identity-link-task-dev"
    assert set(value["Type"] for value in template["Resources"].values()) <= {
        "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::CDK::Metadata",
    }
    trust, = role["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {
        "StringEquals": {"aws:SourceAccount": "573693340100"},
        "ArnLike": {"aws:SourceArn": "arn:aws:ecs:ap-southeast-2:573693340100:*"},
    }
    policy, = (value["Properties"] for value in template["Resources"].values()
               if value["Type"] == "AWS::IAM::Policy")
    assert policy["Roles"] == [{"Ref": role_id}]
    assert template["Outputs"]["TaskRoleId"]["Value"] == {"Fn::GetAtt": [role_id, "RoleId"]}
    assert "SeparateStorageKeys" in template["Rules"]

    statements = policy["PolicyDocument"]["Statement"]
    by_sid = {s["Sid"]: s for s in statements if "Sid" in s}
    principal = {"pk", "epoch", "suspended", "deletion_lock_request", "withdrawal_status",
                 "withdrawal_expiry_trial_id", "synthetic_withdrawal_test", "vault_id"}
    vault = {"pk", "sk", "internal_user_id", "capsule_locator", "provision_request_id", "state", "revision"}
    capsule = {"pk", "sk", "state", "revision"}
    expected = {
        "ReadPrincipalLink": ("GetItem", "auth-sessions", "USER#*", principal),
        "ReadVaultMetadata": ("GetItem", "identity-vault", "????????-????-????-????-????????????",
                              vault | {"deletion_request_id"}),
        "ReadCapsuleMetadata": ("GetItem", "link-capsule", "?" * 43, capsule | {"deletion_request_id"}),
        "SetPrincipalLinkInTransaction": ("UpdateItem", "auth-sessions", "USER#*", principal),
        "CreateVaultMetadataInTransaction": ("UpdateItem", "identity-vault", "????????-????-????-????-????????????", vault),
        "CreateCapsuleMetadataInTransaction": ("UpdateItem", "link-capsule", "?" * 43, capsule),
    }
    assert set(by_sid) == set(expected)
    for sid, (action, table, leading, fields) in expected.items():
        statement = by_sid[sid]
        assert statement["Effect"] == "Allow" and statement["Action"] == f"dynamodb:{action}"
        assert statement["Resource"] == f"arn:aws:dynamodb:ap-southeast-2:573693340100:table/foodtech-{table}-dev"
        condition = statement["Condition"]
        assert condition["ForAllValues:StringLike"] == {"dynamodb:LeadingKeys": [leading]}
        assert set(condition["ForAllValues:StringEquals"]["dynamodb:Attributes"]) == fields
        assert condition["Null"]["dynamodb:LeadingKeys"] == condition["Null"]["dynamodb:Attributes"] == "false"
        assert condition["StringEquals"]["aws:RequestedRegion"] == "ap-southeast-2"
        if action == "GetItem":
            assert condition["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
            assert condition["Null"]["dynamodb:EnclosingOperation"] == "true"
        else:
            assert condition["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
            assert condition["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}

    kms = [s for s in statements if "Sid" not in s]
    assert len(kms) == 2
    tables = {"IdentityVaultStorageKeyArn": "foodtech-identity-vault-dev",
              "LinkCapsuleStorageKeyArn": "foodtech-link-capsule-dev"}
    for grant in kms:
        table = tables.pop(grant["Resource"]["Ref"])
        assert grant["Effect"] == "Allow" and grant["Action"] == "kms:Decrypt"
        assert grant["Condition"] == {"StringEquals": {
            "aws:RequestedRegion": "ap-southeast-2",
            "kms:ViaService": "dynamodb.ap-southeast-2.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "573693340100",
            "kms:EncryptionContext:aws:dynamodb:tableName": table,
        }}


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
