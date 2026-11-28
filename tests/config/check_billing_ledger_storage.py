"""Check the opt-in billing ledger and the bound storage-key configuration."""

import json
import sys
from pathlib import Path


def verify(path):
    template = json.loads(path.read_text(encoding="utf-8"))
    assembly = json.loads(path.with_name("manifest.json").read_text(encoding="utf-8"))
    stack = assembly["artifacts"]["FoodtechBillingLedgerStorage-dev"]
    assert stack["properties"]["terminationProtection"] is True
    resources = template["Resources"]
    assert {row["Type"] for row in resources.values()} <= {
        "AWS::DynamoDB::Table", "AWS::KMS::Key", "AWS::CDK::Metadata",
    }
    table, = (row for row in resources.values() if row["Type"] == "AWS::DynamoDB::Table")
    key_id, = (key for key, row in resources.items() if row["Type"] == "AWS::KMS::Key")
    key = resources[key_id]
    for resource in (table, key):
        assert resource["DeletionPolicy"] == resource["UpdateReplacePolicy"] == "Retain"
    assert key["Properties"]["EnableKeyRotation"] is True
    props = table["Properties"]
    assert props["TableName"] == "foodtech-billing-ledger-dev"
    assert props["BillingMode"] == "PAY_PER_REQUEST" and props["DeletionProtectionEnabled"] is True
    assert props["KeySchema"] == [{"AttributeName": "pk", "KeyType": "HASH"}, {"AttributeName": "sk", "KeyType": "RANGE"}]
    assert props["SSESpecification"] == {"SSEEnabled": True, "SSEType": "KMS", "KMSMasterKeyId": {"Fn::GetAtt": [key_id, "Arn"]}}
    assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True, "RecoveryPeriodInDays": 7}
    assert props["TimeToLiveSpecification"] == {"AttributeName": "detail_expires_at", "Enabled": True}
    assert not {"GlobalSecondaryIndexes", "LocalSecondaryIndexes", "StreamSpecification", "ResourcePolicy"} & props.keys()


if __name__ == "__main__":
    verify(Path(sys.argv[1]))
