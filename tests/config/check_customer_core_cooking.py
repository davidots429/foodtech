"""Check the opt-in customer Core cooking data-plane policies."""

import json
from pathlib import Path
import sys


def read(directory, suffix):
    return json.loads((Path(directory) / f"Foodtech{suffix}-dev.template.json").read_text())


def condition(keys, principal, operation):
    return {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": keys},
        "Null": {"dynamodb:LeadingKeys": "false"},
        "StringEquals": {
            **principal,
            **({"dynamodb:EnclosingOperation": "TransactWriteItems"} if operation == "mutation" else {}),
        },
        **({"StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"}} if operation != "read" else {}),
    }


if __name__ == "__main__":
    baseline, enabled, account = sys.argv[1:]
    region = "ap-southeast-2"
    role_caller = {"aws:RequestedRegion": region}
    endpoint_caller = {"aws:PrincipalAccount": account, "aws:RequestedRegion": region}
    uuid = "????????-????-????-????-????????????"
    job = f"SCOPE#USER#{uuid}#JOB#{uuid}"
    listing = f"SCOPE#USER#{uuid}#JOBS"
    aggregate = f"SCOPE#USER#{uuid}#AGGREGATE#" + "?" * 64
    table = f"arn:aws:dynamodb:{region}:{account}:table/foodtech-cooking-jobs-dev"

    def work_statements(caller, *, endpoint=False):
        job_keys = [job]
        listed, aggregated = listing, aggregate
        if endpoint:
            job_keys = [f"SCOPE#USER#*#JOB#{first}*" for first in "0123456789abcdef"]
            listed, aggregated = "SCOPE#USER#*#JOBS", "SCOPE#USER#*#AGGREGATE#*"
        def conditions(keys, operation):
            checks = condition(keys, caller, operation)
            if endpoint:
                checks["ArnEquals"] = {"aws:PrincipalArn": {"Ref": "CustomerCoreBusinessRoleArn"}}
            return checks
        return [
            {"Action": actions, "Resource": table, "Effect": "Allow",
             "Condition": conditions(keys, operation)}
            for actions, keys, operation in [
                (["dynamodb:GetItem", "dynamodb:Query"], [*job_keys, listed, aggregated], "read"),
                (["dynamodb:PutItem", "dynamodb:UpdateItem"], [*job_keys, listed, aggregated], "mutation"),
                ("dynamodb:ConditionCheckItem", [*job_keys, aggregated], "condition-check"),
            ]
        ]

    previous = read(baseline, "CustomerCoreRuntime")
    runtime = read(enabled, "CustomerCoreRuntime")
    before, after = previous["Resources"], runtime["Resources"]
    assert before.keys() == after.keys()
    policy, = [key for key in after if key.startswith("BusinessRoleDefaultPolicy")]
    assert {key for key in after if after[key] != before[key]} == {policy, "CoreTask"}
    old_policy = before[policy]["Properties"]["PolicyDocument"]["Statement"]
    new_policy = after[policy]["Properties"]["PolicyDocument"]["Statement"]
    old_environment = before["CoreTask"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    new_environment = after["CoreTask"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    assert [item for item in new_environment if item not in old_environment] == [
        {"Name": "FOODTECH_CUSTOMER_CORE_COOKING_TABLE", "Value": "foodtech-cooking-jobs-dev"},
    ]
    assert [item for item in new_environment if item["Name"] != "FOODTECH_CUSTOMER_CORE_COOKING_TABLE"] == old_environment
    new_environment[:] = old_environment
    assert after["CoreTask"] == before["CoreTask"]
    additions = [item for item in new_policy if item not in old_policy]
    assert [item for item in new_policy if item not in additions] == old_policy
    assert additions == [
        {"Action": "dynamodb:ConditionCheckItem", "Effect": "Allow",
         "Resource": f"arn:aws:dynamodb:{region}:{account}:table/foodtech-auth-sessions-dev",
         "Condition": condition([f"USER#{uuid}"], role_caller, "condition-check")},
        *work_statements(role_caller),
    ]

    previous = read(baseline, "AiClaimPrivateFoundation")
    foundation = read(enabled, "AiClaimPrivateFoundation")
    before, after = previous["Resources"], foundation["Resources"]
    assert before.keys() == after.keys()
    endpoint, = [key for key in after if after[key] != before[key]]
    assert endpoint.startswith("VpcClaimTables")
    old_policy = before[endpoint]["Properties"]["PolicyDocument"]["Statement"]
    new_policy = after[endpoint]["Properties"]["PolicyDocument"]["Statement"]
    assert [item for item in new_policy if item["Resource"] != table] == old_policy
    assert [item for item in new_policy if item["Resource"] == table] == [
        {**item, "Principal": {"AWS": "*"}} for item in work_statements(endpoint_caller, endpoint=True)
    ]
