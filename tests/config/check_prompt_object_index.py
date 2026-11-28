"""Check the initially closed prompt ownership table and encryption boundary."""

import json
import sys
from pathlib import Path


resources = json.loads(Path(sys.argv[1]).read_text())["Resources"]
table, = (item for item in resources.values() if item["Type"] == "AWS::DynamoDB::Table")
key_id, = (name for name, item in resources.items() if item["Type"] == "AWS::KMS::Key")
assert all(item["Type"] in {"AWS::KMS::Key", "AWS::DynamoDB::Table", "AWS::CDK::Metadata"}
           for item in resources.values())
assert table["DeletionPolicy"] == table["UpdateReplacePolicy"] == "Retain"
assert resources[key_id]["Properties"]["EnableKeyRotation"] is True
props = table["Properties"]
assert props["TableName"] == "foodtech-prompt-object-index-dev"
assert props["DeletionProtectionEnabled"] is True
assert props["BillingMode"] == "PAY_PER_REQUEST"
assert props["KeySchema"] == [{"AttributeName": "pk", "KeyType": "HASH"},
                             {"AttributeName": "sk", "KeyType": "RANGE"}]
assert props["SSESpecification"] == {"SSEEnabled": True, "SSEType": "KMS",
                                     "KMSMasterKeyId": {"Fn::GetAtt": [key_id, "Arn"]}}
assert props["PointInTimeRecoverySpecification"] == {"PointInTimeRecoveryEnabled": True,
                                                      "RecoveryPeriodInDays": 7}
statement, = props["ResourcePolicy"]["PolicyDocument"]["Statement"]
assert statement["Effect"] == "Deny" and statement["Principal"] == {"AWS": "*"}
assert "Condition" not in statement
assert set(statement["Action"]) == {"dynamodb:" + action for action in (
    "BatchGetItem", "BatchWriteItem", "ConditionCheckItem", "DeleteItem", "GetItem", "PutItem",
    "Query", "Scan", "UpdateItem", "PartiQLDelete", "PartiQLInsert", "PartiQLSelect", "PartiQLUpdate",
)}
expected_arn = ":dynamodb:ap-southeast-2:123456789012:table/foodtech-prompt-object-index-dev"
assert statement["Resource"] == {"Fn::Join": ["", ["arn:", {"Ref": "AWS::Partition"}, expected_arn]]}
