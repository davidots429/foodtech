"""Check the optional private identity-link lane above the composed foundation."""

from collections import Counter
from copy import deepcopy
import json
from pathlib import Path
import sys

from check_admin_private_connectivity import endpoint_name, policy_size_bound, policy_statements, verify_endpoint_wildcards


ACCOUNT = "573693340100"
REGION = "ap-southeast-2"
TASK = f"arn:aws:iam::{ACCOUNT}:role/foodtech-identity-link-task-dev"
EXECUTION = {"Ref": "IdentityLinkExecutionRoleArn"}
CORE_EXECUTION = {"Ref": "CustomerCoreIdentityLinkExecutionRoleArn"}


def check(before, after):
    original, current = before["Resources"], after["Resources"]
    assert set(original) <= set(current)
    changed = [current[name] for name in original if original[name] != current[name]]
    assert {row["Type"] for row in changed} == {"AWS::EC2::VPCEndpoint"}
    assert {endpoint_name(row) for row in changed} == {
        "ecr.api", "ecr.dkr", "logs", "secretsmanager", "kms", "sqs", "dynamodb",
    }
    additions = [row for name, row in current.items() if name not in original]
    assert Counter(row["Type"] for row in additions) == {
        "AWS::EC2::SecurityGroup": 2, "AWS::EC2::SecurityGroupEgress": 5,
        "AWS::EC2::SecurityGroupIngress": 3, "AWS::EC2::VPCEndpoint": 1,
    }
    assert set(after["Parameters"]) - set(before["Parameters"]) == {
        "IdentityLinkExecutionRoleArn", "CustomerCoreIdentityLinkExecutionRoleArn",
        "IdentityLinkTlsMaterialArn", "IdentityLinkTlsVersionId",
        "CustomerCoreIdentityLinkTlsMaterialArn", "CustomerCoreIdentityLinkTlsVersionId",
    }
    assert set(after["Outputs"]) - set(before["Outputs"]) == {"IdentityLinkSecurityGroupId"}
    groups = after["Outputs"]
    sts_group = {"Fn::GetAtt": ["IdentityLinkSts", "GroupId"]}
    core = groups["CustomerCoreApiSecurityGroupId"]["Value"]
    link = groups["IdentityLinkSecurityGroupId"]["Value"]
    endpoints = groups["EndpointSecurityGroupId"]["Value"]
    for direction, expected in (
        ("Ingress", [(443, endpoints, link), (443, sts_group, link), (8451, link, core)]),
        ("Egress", [(8451, core, link), (443, link, endpoints), (443, link, sts_group),
                    (443, link, {"Ref": "S3PrefixListId"}), (443, link, {"Ref": "DynamoDbPrefixListId"})]),
    ):
        rules = [row["Properties"] for row in additions if row["Type"] == f"AWS::EC2::SecurityGroup{direction}"]
        actual = []
        for rule in rules:
            assert rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"]
            peer = rule.get("SourceSecurityGroupId") if direction == "Ingress" else (
                rule.get("DestinationSecurityGroupId") or rule.get("DestinationPrefixListId")
            )
            actual.append((rule["FromPort"], rule["GroupId"], peer))
        assert len(actual) == len(expected) and all(rule in actual for rule in expected)

    by_service = {endpoint_name(row): row for row in current.values() if row["Type"] == "AWS::EC2::VPCEndpoint"}
    sts = by_service["sts"]
    assert sts["Properties"]["SubnetIds"] == [groups["IntakeSubnetId"]["Value"]]
    assert sts["Properties"]["SecurityGroupIds"] == [sts_group]
    assert sts["Properties"]["PrivateDnsEnabled"] is True
    statement, = policy_statements(sts)
    assert statement["Action"] == "sts:GetCallerIdentity" and statement["Resource"] == "*"
    assert statement["Condition"]["ArnEquals"] == {"aws:PrincipalArn": TASK}

    scoped = {}
    for name, original_resource in original.items():
        if original_resource["Type"] != "AWS::EC2::VPCEndpoint" or name not in current:
            continue
        service = endpoint_name(original_resource)
        if service == "s3":
            assert current[name] == original_resource
            continue
        previous, updated = (deepcopy(row["Properties"]) for row in (original_resource, current[name]))
        del previous["PolicyDocument"], updated["PolicyDocument"]
        assert previous == updated
        kept, extra = [], []
        for entry in policy_statements(current[name]):
            row = deepcopy(entry)
            conditions = row["Condition"]
            role = conditions.get("ArnEquals", {}).get("aws:PrincipalArn")
            if role in (TASK, EXECUTION, CORE_EXECUTION):
                extra.append(row)
            else:
                exclusions = conditions.get("ArnNotEquals", {}).get("aws:PrincipalArn", [])
                if TASK in exclusions or EXECUTION in exclusions:
                    assert TASK in exclusions and EXECUTION in exclusions
                    residual = [ref for ref in exclusions if ref not in (TASK, EXECUTION)]
                    if residual:
                        conditions["ArnNotEquals"]["aws:PrincipalArn"] = residual
                    else:
                        del conditions["ArnNotEquals"]
                kept.append(row)
        assert kept == policy_statements(original_resource)
        scoped[service] = extra
        all_statements = policy_statements(current[name])
        verify_endpoint_wildcards(all_statements)
        size = policy_size_bound(current[name]["Properties"]["PolicyDocument"], ACCOUNT)
        assert size <= 20_480, (service, size)
        print(f"{service}: at most {size} endpoint policy characters")

    assert {name: len(rows) for name, rows in scoped.items()} == {
        "ecr.api": 2, "ecr.dkr": 1, "logs": 1, "secretsmanager": 2, "kms": 0, "sqs": 0, "dynamodb": 2,
    }
    secrets = scoped["secretsmanager"]
    for row, prefix, role in ((secrets[0], "IdentityLink", EXECUTION),
                              (secrets[1], "CustomerCoreIdentityLink", CORE_EXECUTION)):
        assert row["Action"] == "secretsmanager:GetSecretValue"
        assert row["Resource"] == {"Ref": prefix + "TlsMaterialArn"}
        assert row["Condition"]["ArnEquals"] == {"aws:PrincipalArn": role}
        assert row["Condition"]["StringEquals"]["secretsmanager:VersionId"] == {"Ref": prefix + "TlsVersionId"}
    tables = {f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/foodtech-{name}-dev"
              for name in ("auth-sessions", "identity-vault", "link-capsule")}
    reads, writes = scoped["dynamodb"]
    for row in (reads, writes):
        assert set(row["Resource"]) == tables
        assert row["Condition"]["ArnEquals"] == {"aws:PrincipalArn": TASK}
        assert row["Condition"]["Null"]["dynamodb:LeadingKeys"] == "false"
        assert row["Condition"]["Null"]["dynamodb:Attributes"] == "false"
    assert reads["Action"] == "dynamodb:GetItem"
    assert reads["Condition"]["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
    assert writes["Action"] == "dynamodb:UpdateItem"
    assert writes["Condition"]["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"


if __name__ == "__main__":
    check(*(json.loads(Path(path).read_text()) for path in sys.argv[1:]))
