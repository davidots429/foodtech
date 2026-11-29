"""Check opt-in adds only the sparse withdrawal index to the existing table."""
import json
from pathlib import Path
import sys


def read(path):
    return json.loads(Path(path).read_text())


before, after = map(read, sys.argv[1:])
logical_id, = [name for name, row in before["Resources"].items()
               if row["Type"] == "AWS::DynamoDB::Table"]
table = after["Resources"][logical_id]["Properties"]
index, = table.pop("GlobalSecondaryIndexes")
assert index == {
    "IndexName": "WithdrawalDue",
    "KeySchema": [{"AttributeName": "withdrawal_dispatch_state", "KeyType": "HASH"},
                  {"AttributeName": "withdrawal_deadline", "KeyType": "RANGE"}],
    "Projection": {"ProjectionType": "INCLUDE", "NonKeyAttributes": ["withdrawal_request_id"]},
}
attributes = table["AttributeDefinitions"]
assert {item["AttributeName"]: item["AttributeType"] for item in attributes} == {
    "pk": "S", "withdrawal_dispatch_state": "S", "withdrawal_deadline": "N",
}
table["AttributeDefinitions"] = [item for item in attributes if item["AttributeName"] == "pk"]
assert before == after
