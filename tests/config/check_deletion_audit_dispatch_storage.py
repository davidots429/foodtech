"""Check that the dispatcher uses an isolated development coordination table."""
import json
import sys
from pathlib import Path


def verify(assembly):
    stack = "FoodtechDeletionAuditDispatchStorage-dev"
    resources = json.loads((assembly / f"{stack}.template.json").read_text())["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::DynamoDB::Table", "AWS::KMS::Key", "AWS::CDK::Metadata",
    }
    key_id, = [name for name, row in resources.items() if row["Type"] == "AWS::KMS::Key"]
    key = resources[key_id]
    table, = [row for row in resources.values() if row["Type"] == "AWS::DynamoDB::Table"]
    assert all(row["DeletionPolicy"] == row["UpdateReplacePolicy"] == "Retain" for row in (key, table))
    assert key["Properties"]["EnableKeyRotation"] is True
    config = table["Properties"]
    assert config["TableName"] == "foodtech-audit-dispatch-dev"
    assert config["BillingMode"] == "PAY_PER_REQUEST"
    assert config["DeletionProtectionEnabled"] is True
    assert config["KeySchema"] == [{"AttributeName": "pk", "KeyType": "HASH"},
                                   {"AttributeName": "sk", "KeyType": "RANGE"}]
    assert config["SSESpecification"] == {
        "SSEEnabled": True, "SSEType": "KMS", "KMSMasterKeyId": {"Fn::GetAtt": [key_id, "Arn"]},
    }
    assert config["PointInTimeRecoverySpecification"] == {
        "PointInTimeRecoveryEnabled": True, "RecoveryPeriodInDays": 7,
    }
    assert {"GlobalSecondaryIndexes", "LocalSecondaryIndexes", "StreamSpecification", "TimeToLiveSpecification"}.isdisjoint(config)
    manifest = json.loads((assembly / "manifest.json").read_text())
    assert manifest["artifacts"][stack]["properties"]["terminationProtection"] is True


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
