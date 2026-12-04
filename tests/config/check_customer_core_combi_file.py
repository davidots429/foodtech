"""Compare the Core baseline with the optional Combi file authorization."""

import sys

from check_customer_core_cooking import condition, read


if __name__ == "__main__":
    baseline, enabled, account = sys.argv[1:]
    region = "ap-southeast-2"
    uuid = "????????-????-????-????-????????????"
    prefix = f"SCOPE#USER#{uuid}"
    meal = f"{prefix}#COMBI_MEAL#{uuid}"
    source, live, meals = f"{meal}#SOURCE", f"{meal}#LIVE", f"{prefix}#COMBI_MEALS"
    refresh = f"{prefix}#COMBI_REFRESH#{uuid}"
    table = f"arn:aws:dynamodb:{region}:{account}:table/foodtech-cooking-jobs-dev"

    def grants(principal, *, endpoint=False):
        match = "SCOPE#USER#*#COMBI_MEAL#*"
        def keys_for_policy(keys):
            if not endpoint:
                return keys
            return [{meal: match, source: f"{match}#SOURCE", live: f"{match}#LIVE",
                     meals: "SCOPE#USER#*#COMBI_MEALS", refresh: "SCOPE#USER#*#COMBI_REFRESH#*"}[key] for key in keys]
        def conditions(keys, caller, operation):
            checks = condition(keys_for_policy(keys), caller, operation)
            if endpoint:
                checks["ArnEquals"] = {"aws:PrincipalArn": {"Ref": "CustomerCoreBusinessRoleArn"}}
            return checks
        listing = conditions([meals], {**principal, "dynamodb:Select": "SPECIFIC_ATTRIBUTES"}, "read")
        listing["Null"]["dynamodb:Attributes"] = "false"
        listing["ForAllValues:StringEquals"] = {"dynamodb:Attributes": ["pk", "sk", "meal_batch_id"]}
        return [
            {"Action": f"dynamodb:{action}", "Resource": table, "Effect": "Allow",
             "Condition": listing if operation == "list-meal-refs" else conditions(keys, principal, operation)}
            for action, keys, operation in (
                ("GetItem", [meal, source, live], "read"),
                ("Query", [meal, live], "read"),
                ("Query", [meals], "list-meal-refs"),
                ("PutItem", [meal, source, meals, refresh], "mutation"),
                ("UpdateItem", [meals], "mutation"),
                ("ConditionCheckItem", [meal, live], "condition-check"),
            )
        ]

    before, after = [read(directory, "CustomerCoreRuntime")["Resources"] for directory in (baseline, enabled)]
    assert before.keys() == after.keys()
    business, = [key for key in after if key.startswith("BusinessRoleDefaultPolicy")]
    assert {key for key in after if after[key] != before[key]} == {business, "CoreTask"}
    before_env, after_env = [resources["CoreTask"]["Properties"]["ContainerDefinitions"][0]["Environment"]
                             for resources in (before, after)]
    assert [item for item in after_env if item not in before_env] == [
        {"Name": "FOODTECH_CUSTOMER_CORE_COMBI_FILE_ENABLED", "Value": "true"},
    ]
    after_env.remove({"Name": "FOODTECH_CUSTOMER_CORE_COMBI_FILE_ENABLED", "Value": "true"})
    assert after["CoreTask"] == before["CoreTask"]
    old, new = [resources[business]["Properties"]["PolicyDocument"]["Statement"] for resources in (before, after)]
    changes = grants({"aws:RequestedRegion": region})
    assert [item for item in new if item in old] == old
    assert [item for item in new if item not in old] == changes

    before, after = [read(directory, "AiClaimPrivateFoundation")["Resources"] for directory in (baseline, enabled)]
    assert before.keys() == after.keys()
    endpoint, = [key for key in after if after[key] != before[key]]
    assert endpoint.startswith("VpcClaimTables")
    old, new = [resources[endpoint]["Properties"]["PolicyDocument"]["Statement"] for resources in (before, after)]
    changes = [{**item, "Principal": {"AWS": "*"}} for item in grants({"aws:PrincipalAccount": account, "aws:RequestedRegion": region}, endpoint=True)]
    assert [item for item in new if item in old] == old
    assert [item for item in new if item not in old] == changes
