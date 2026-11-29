"""Check the administrator connectivity delta and task/endpoint policy parity."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import re
import string
import sys


ROLE_PARAMETERS = ("AdminApiRoleArn", "AdminApiExecutionRoleArn", "AdminWebExecutionRoleArn")
ROLE_REFS = [{"Ref": key} for key in ROLE_PARAMETERS]
CORE_ROLE = {"Ref": "CustomerCoreBusinessRoleArn"}


def endpoint_name(resource):
    name = resource["Properties"]["ServiceName"]
    return name.removeprefix("com.amazonaws.ap-southeast-2.") if isinstance(name, str) else name["Fn::Join"][1][-1][1:]


def policy_statements(resource):
    return resource["Properties"]["PolicyDocument"]["Statement"]


def compare_endpoint(before, after, account):
    earlier, current = (deepcopy(resource["Properties"]) for resource in (before, after))
    del earlier["PolicyDocument"], current["PolicyDocument"]
    assert earlier == current
    shared, scoped = [], []
    for statement in policy_statements(after):
        statement = deepcopy(statement)
        conditions = statement["Condition"]
        admin = conditions.get("ArnEquals", {}).get("aws:PrincipalArn")
        if admin in ROLE_REFS:
            assert set(conditions.pop("ArnEquals")) == {"aws:PrincipalArn"}
            assert conditions["StringEquals"].pop("aws:PrincipalAccount") == account
            assert statement.pop("Principal") == {"AWS": "*"}
            scoped.append((admin["Ref"], statement))
        else:
            if admin == CORE_ROLE:
                assert "ArnNotEquals" not in conditions
            elif "aws:PrincipalArn" not in conditions.get("StringEquals", {}):
                assert conditions.pop("ArnNotEquals") == {"aws:PrincipalArn": ROLE_REFS}
            shared.append(statement)
    assert shared == policy_statements(before)
    return scoped


def verify(baseline, foundation, tasks, account):
    original, changed = baseline["Resources"], foundation["Resources"]
    assert set(original) <= set(changed)
    additions = [row for key, row in changed.items() if key not in original]
    assert Counter(row["Type"] for row in additions) == {
        "AWS::EC2::SecurityGroup": 2, "AWS::EC2::SecurityGroupEgress": 7, "AWS::EC2::SecurityGroupIngress": 3,
    }
    changed_resources = {key for key in original if original[key] != changed[key]}
    assert all(changed[key]["Type"] == "AWS::EC2::VPCEndpoint" for key in changed_resources)
    assert {endpoint_name(changed[key]) for key in changed_resources} == {
        "ecr.api", "ecr.dkr", "logs", "kms", "dynamodb", "secretsmanager", "sqs",
    }
    assert set(foundation["Parameters"]) - set(baseline["Parameters"]) == {*ROLE_PARAMETERS, "AdminRefreshKeyArn"}
    assert set(foundation["Outputs"]) - set(baseline["Outputs"]) == {"AdminWebSecurityGroupId", "AdminApiSecurityGroupId"}
    for key in ROLE_PARAMETERS:
        parameter = foundation["Parameters"][key]
        assert "Default" not in parameter
        assert re.fullmatch(parameter["AllowedPattern"], f"arn:aws:iam::{account}:role/exampleRole")
        assert not re.fullmatch(parameter["AllowedPattern"], "arn:aws:iam::000000000000:role/exampleRole")
        assert not re.fullmatch(parameter["AllowedPattern"], f"arn:aws:iam::{account}:user/exampleRole")
    pairs = foundation["Rules"]["DistinctAdminRoles"]["Assertions"]
    assert all({"Fn::Not": [{"Fn::Equals": [role, CORE_ROLE]}]} in
               [pair["Assert"] for pair in pairs] for role in ROLE_REFS)

    web = foundation["Outputs"]["AdminWebSecurityGroupId"]["Value"]
    api = foundation["Outputs"]["AdminApiSecurityGroupId"]["Value"]
    endpoint_group = foundation["Outputs"]["EndpointSecurityGroupId"]["Value"]
    s3 = {"Ref": "S3PrefixListId"}
    dynamo = {"Ref": "DynamoDbPrefixListId"}
    outbound = [row["Properties"] for row in additions if row["Type"] == "AWS::EC2::SecurityGroupEgress"]
    inbound = [row["Properties"] for row in additions if row["Type"] == "AWS::EC2::SecurityGroupIngress"]
    assert all(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] for rule in outbound + inbound)
    assert outbound and all("CidrIpv6" not in rule for rule in outbound + inbound)
    for group, expected in ((web, [(8080, api), (443, endpoint_group), (443, s3)]),
                            (api, [(443, endpoint_group), (443, s3), (443, dynamo), (443, "0.0.0.0/0")])):
        rules = [(rule["FromPort"], rule.get("DestinationSecurityGroupId",
                  rule.get("DestinationPrefixListId", rule.get("CidrIp"))))
                 for rule in outbound if rule["GroupId"] == group]
        assert len(rules) == len(expected) and all(entry in rules for entry in expected)
    assert all("CidrIp" not in rule for rule in inbound)
    assert [(rule["SourceSecurityGroupId"], rule["FromPort"]) for rule in inbound if rule["GroupId"] == api] == [(web, 8080)]
    assert all(rule["GroupId"] != web for rule in inbound)
    for logical in ("AdminApi", "AdminWeb"):
        properties = changed[logical]["Properties"]
        assert "SecurityGroupIngress" not in properties
        assert properties["VpcId"] == baseline["Outputs"]["VpcId"]["Value"]

    task_policies = {item["Properties"]["Roles"][0]["Ref"]: item["Properties"]["PolicyDocument"]["Statement"]
                     for item in tasks["Resources"].values() if item["Type"] == "AWS::IAM::Policy"}
    roles = {parameter: tasks["Outputs"][parameter]["Value"]["Fn::GetAtt"][0] for parameter in ROLE_PARAMETERS}
    exact = {
        name: [(role, endpoint_policy(policy, name)) for role, role_id in roles.items() for policy in task_policies[role_id]
               if classify(policy, name)]
        for name in ("ecr.api", "ecr.dkr", "logs", "kms", "dynamodb", "secretsmanager", "sqs")
    }
    for logical in changed_resources:
        name = endpoint_name(changed[logical])
        scoped = compare_endpoint(original[logical], changed[logical], account)
        assert len(scoped) == len(exact[name])
        assert all(entry in scoped for entry in exact[name]), name
        statements = policy_statements(changed[logical])
        verify_endpoint_wildcards(statements)
        size = policy_size_bound(changed[logical]["Properties"]["PolicyDocument"], account)
        assert size <= 20_480, (name, size)
        print(f"{name}: at most {size} endpoint policy characters")
    original_s3, = [row for row in original.values()
                    if row["Type"] == "AWS::EC2::VPCEndpoint" and endpoint_name(row) == "s3"]
    current_s3, = [row for row in changed.values()
                   if row["Type"] == "AWS::EC2::VPCEndpoint" and endpoint_name(row) == "s3"]
    assert current_s3 == original_s3


def endpoint_policy(policy, name):
    result = deepcopy(policy)
    conditions = result["Condition"]
    if name == "kms":
        assert conditions.pop("StringLike") == {"kms:EncryptionContext:session_hash": "?" * 64}
        conditions["Null"] = {"kms:EncryptionContext:session_hash": "false"}
    if name == "dynamodb":
        key, = conditions["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
        if key == "USER#?*":
            keys = [f"USER#{first}*" for first in string.ascii_uppercase + string.ascii_lowercase + string.digits + "_-"]
        elif key.startswith(("ADMIN#FLOW#", "ADMIN#SESSION#")) or key == "TENANT#?*":
            keys = [key.split("?")[0] + "*"]
        else:
            assert key == "REQUESTED"
            keys = [key]
        conditions["ForAllValues:StringLike"]["dynamodb:LeadingKeys"] = keys
    return result


def verify_endpoint_wildcards(statements):
    # PrivateLink string wildcard operands need six contiguous literal characters
    # immediately before or after each wildcard. IAM role conditions are separate.
    for statement in statements:
        for operator, fields in statement.get("Condition", {}).items():
            if "StringLike" not in operator and "StringNotLike" not in operator:
                continue
            for operand in fields.values():
                for pattern in operand if isinstance(operand, list) else [operand]:
                    assert isinstance(pattern, str), pattern
                    for wildcard in re.finditer(r"[?*]", pattern):
                        assert re.search(r"[^?*]{6}$", pattern[:wildcard.start()]) or re.match(
                            r"[^?*]{6}", pattern[wildcard.end():]), (operator, pattern)


def policy_size_bound(document, account):
    # Replace variable values with conservative lengths before checking the
    # compact endpoint document. Keeping any intrinsic syntax adds margin.
    def expanded(value):
        if isinstance(value, dict) and set(value) == {"Ref"}:
            return f"arn:aws:iam::{account}:role/" + "r" * 64 if value["Ref"].endswith("RoleArn") else "x" * 200
        if isinstance(value, dict):
            return {key: expanded(part) for key, part in value.items()}
        if isinstance(value, list):
            return [expanded(part) for part in value]
        return value
    return len(json.dumps(expanded(document), separators=(",", ":")))


def classify(policy, name):
    actions = policy["Action"] if isinstance(policy["Action"], list) else [policy["Action"]]
    if name.startswith("ecr"):
        return any(action.startswith("ecr:") and
                   (name == "ecr.api" or action != "ecr:GetAuthorizationToken") for action in actions)
    return name in ("logs", "kms", "dynamodb") and any(action.startswith(name + ":") for action in actions)


if __name__ == "__main__":
    before, after, tasks, account = sys.argv[1:]
    verify(*(json.loads(Path(path).read_text()) for path in (before, after, tasks)), account)
