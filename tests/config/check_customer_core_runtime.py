"""Check the opt-in Core task, narrow state access, and proxy boundary."""

from collections import Counter
import json
from pathlib import Path
import re
import sys


REGION = "ap-southeast-2"
LOG_PATH = "/foodtech/dev/customer-core-api:log-stream:app/core/*"
AUTH_TABLE = "foodtech-auth-sessions-dev"
TIER_TABLE = "foodtech-tier-requests-dev"
TIER_KEY = "TENANT#????????-????-????-????-????????????"
ENROLLMENT_KEY = "CONTROL#PRINCIPAL_ENROLLMENT"
USER_KEY = "USER#????????-????-????-????-????????????"
KMS_CONTEXT = {
    "kms:EncryptionContext:purpose": "COGNITO_REFRESH_TOKEN",
    "kms:EncryptionContext:environment": "dev",
    "kms:EncryptionContext:schema_version": "1",
    "kms:EncryptionContext:surface": "customer",
}


def verify_runtime(template, account):
    resources = template["Resources"]
    task = resources["CoreTask"]["Properties"]
    service = resources["CoreService"]["Properties"]
    assert task["RequiresCompatibilities"] == ["FARGATE"] and task["NetworkMode"] == "awsvpc"
    assert task["TaskRoleArn"] != task["ExecutionRoleArn"]
    container, = task["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "CoreImageUri"} and container["User"] == "10001:10001"
    image_pattern = template["Parameters"]["CoreImageUri"]["AllowedPattern"]
    repository = f"{account}.dkr.ecr.{REGION}.amazonaws.com/foodtech/business-api"
    assert re.fullmatch(image_pattern, repository + "@sha256:" + "a" * 64)
    assert not re.fullmatch(image_pattern, repository + ":latest")
    assert container["ReadonlyRootFilesystem"] is True and container["Privileged"] is False
    assert container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
    assert container["PortMappings"] == [{"ContainerPort": 8080, "Protocol": "tcp"}]
    assert "'/healthz'" in container["HealthCheck"]["Command"][-1]
    assert "Secrets" not in container
    env = {e["Name"]: e["Value"] for e in container["Environment"]}
    assert env["FOODTECH_SERVICE"] == "customer-core-business-api"
    assert env["FOODTECH_SECURE_COOKIES"] == env["FOODTECH_PRINCIPAL_PROVISIONING_ENABLED"] == "true"
    assert env["FOODTECH_AUTH_TABLE"] == AUTH_TABLE and env["FOODTECH_TIER_TABLE"] == TIER_TABLE
    assert env["FOODTECH_COGNITO_ISSUER"] == {
        "Fn::Join": ["", [f"https://cognito-idp.{REGION}.amazonaws.com/", {"Ref": "UserPoolId"}]],
    }
    for surface in ("customer", "admin"):
        assert env[f"FOODTECH_{surface.upper()}_CALLBACK"] == {
            "Fn::Join": ["", [{"Ref": surface.capitalize() + "Web"}, f"/api/auth/{surface}/callback"]],
        }
    assert env["FOODTECH_AUTH_REFRESH_KEY_ARN"] == {"Ref": "AuthRefreshKeyArn"}
    assert service["DesiredCount"] == 0 and service["EnableExecuteCommand"] is False
    assert service["TaskDefinition"] == {"Ref": "CoreTask"} and "LoadBalancers" not in service
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED",
        "SecurityGroups": [{"Ref": "CustomerCoreApiSecurityGroupId"}],
        "Subnets": [{"Ref": "BusinessSubnetId"}],
    }
    assert service["ServiceRegistries"] == [{"RegistryArn": {"Fn::GetAtt": ["CoreRecords", "Arn"]}}]
    dns = resources["CoreRecords"]["Properties"]
    assert dns["Name"] == "core" and dns["NamespaceId"] == {"Ref": "ClaimNamespaceId"}
    assert template["Outputs"]["CustomerCoreApiHostname"]["Value"] == "core.ai-claim.foodtech.internal"
    assert template["Outputs"]["CustomerCoreApiPort"]["Value"] == "8080"
    assert all(not r["Type"].startswith("AWS::EC2::") for r in resources.values())
    expected_trust = {
        "StringEquals": {"aws:SourceAccount": account},
        "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{REGION}:{account}:*"},
    }
    policies = {p["Properties"]["Roles"][0]["Ref"]: p["Properties"]["PolicyDocument"]["Statement"]
                for p in resources.values() if p["Type"] == "AWS::IAM::Policy"}
    for role in ("TaskRoleArn", "ExecutionRoleArn"):
        trust, = resources[task[role]["Fn::GetAtt"][0]]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"} and trust["Condition"] == expected_trust
    execution = policies[task["ExecutionRoleArn"]["Fn::GetAtt"][0]]
    assert [p["Resource"] for p in execution] == [
        "*", f"arn:aws:ecr:{REGION}:{account}:repository/foodtech/business-api",
        f"arn:aws:logs:{REGION}:{account}:log-group:{LOG_PATH}",
    ]
    assert [p["Action"] for p in execution] == [
        "ecr:GetAuthorizationToken", ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage",
                                      "ecr:GetDownloadUrlForLayer"], ["logs:CreateLogStream", "logs:PutLogEvents"],
    ]
    business = policies[task["TaskRoleArn"]["Fn::GetAtt"][0]]
    expected_dynamo = [
        (["PutItem", "DeleteItem"], ["CUSTOMER#FLOW#" + "?" * 43], AUTH_TABLE),
        (["GetItem", "PutItem", "UpdateItem", "DeleteItem"], ["CUSTOMER#SESSION#" + "?" * 43], AUTH_TABLE),
        ("GetItem", [USER_KEY, ENROLLMENT_KEY], AUTH_TABLE),
        ("ConditionCheckItem", [ENROLLMENT_KEY], AUTH_TABLE),
        ("UpdateItem", [USER_KEY], AUTH_TABLE),
        ("GetItem", [TIER_KEY], TIER_TABLE),
    ]
    assert len(business) == len(expected_dynamo) + 2
    for statement, (actions, keys, table) in zip(business, expected_dynamo):
        action = [f"dynamodb:{a}" for a in actions] if isinstance(actions, list) else f"dynamodb:{actions}"
        assert statement["Action"] == action
        assert statement["Resource"] == f"arn:aws:dynamodb:{REGION}:{account}:table/{table}"
        assert statement["Condition"]["ForAllValues:StringLike"] == {"dynamodb:LeadingKeys": keys}
        assert statement["Condition"]["Null"]["dynamodb:LeadingKeys"] == "false"
    for statement in business[3:5]:
        assert statement["Condition"]["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
        assert statement["Condition"]["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
    assert business[4]["Condition"]["ForAllValues:StringEquals"] == {"dynamodb:Attributes": ["pk", "epoch"]}
    assert business[4]["Condition"]["Null"]["dynamodb:Attributes"] == "false"
    cognito, kms = business[-2:]
    assert cognito["Action"] == "cognito-idp:AdminGetUser"
    assert cognito["Resource"] == {
        "Fn::Join": ["", [f"arn:aws:cognito-idp:{REGION}:{account}:userpool/", {"Ref": "UserPoolId"}]],
    }
    assert kms["Action"] == ["kms:GenerateDataKey", "kms:Decrypt"]
    assert kms["Resource"] == {"Ref": "AuthRefreshKeyArn"}
    assert kms["Condition"]["StringEquals"] == {"aws:RequestedRegion": REGION, **KMS_CONTEXT}
    assert kms["Condition"]["StringLike"] == {"kms:EncryptionContext:session_hash": "?" * 64}
    assert all(s["Condition"]["StringEquals"]["aws:RequestedRegion"] == REGION for s in execution + business)


def verify_network(template, baseline, proxy, account):
    resources, previous = template["Resources"], baseline["Resources"]
    additions = [resources[key] for key in resources.keys() - previous.keys()]
    assert Counter(r["Type"] for r in additions) == {
        "AWS::EC2::SecurityGroup": 1, "AWS::EC2::SecurityGroupEgress": 4, "AWS::EC2::SecurityGroupIngress": 1,
    }
    group = template["Outputs"]["CustomerCoreApiSecurityGroupId"]["Value"]
    assert "SecurityGroupIngress" not in resources["CustomerCore"]["Properties"]
    ingress, = [r["Properties"] for r in additions if r["Type"] == "AWS::EC2::SecurityGroupIngress"]
    assert ingress["SourceSecurityGroupId"] == group and ingress["GroupId"] != group
    egress = [r["Properties"] for r in additions if r["Type"] == "AWS::EC2::SecurityGroupEgress"]
    assert all(r["GroupId"] == group and r["FromPort"] == r["ToPort"] == 443 for r in egress)
    assert {r.get("DestinationPrefixListId", {}).get("Ref") for r in egress} == {
        None, "S3PrefixListId", "DynamoDbPrefixListId",
    }
    assert [r["CidrIp"] for r in egress if "CidrIp" in r] == ["0.0.0.0/0"]
    assert previous.keys() <= resources.keys()
    changed = {key: (item["Properties"], resources[key]["Properties"])
               for key, item in previous.items() if item != resources[key]}
    assert len(changed) == 3
    for before, after in changed.values():
        assert {k: v for k, v in before.items() if k != "PolicyDocument"} == {
            k: v for k, v in after.items() if k != "PolicyDocument"
        }

    def statements(service):
        properties, = [p for key, p in changed.items() if key.startswith(service)]
        return [p["PolicyDocument"]["Statement"] for p in properties]

    old_logs, new_logs = statements("VpcLogs")
    assert new_logs[0]["Resource"] == old_logs[0]["Resource"] + [f"arn:aws:logs:{REGION}:{account}:log-group:{LOG_PATH}"]
    old_kms, new_kms = statements("VpcKms")
    assert new_kms[:-1] == old_kms
    assert new_kms[-1]["Resource"] == {"Ref": "CustomerCoreAuthRefreshKeyArn"}
    assert new_kms[-1]["Action"] == ["kms:GenerateDataKey", "kms:Decrypt"]
    assert new_kms[-1]["Condition"] == {
        "StringEquals": {"aws:PrincipalAccount": account, **KMS_CONTEXT},
        "StringLike": {"kms:EncryptionContext:session_hash": "?" * 64},
    }
    old_dynamo, new_dynamo = statements("VpcClaimTables")
    assert new_dynamo[:-1] == old_dynamo
    assert new_dynamo[-1]["Action"] == "dynamodb:GetItem"
    assert new_dynamo[-1]["Resource"] == f"arn:aws:dynamodb:{REGION}:{account}:table/{TIER_TABLE}"
    assert new_dynamo[-1]["Condition"] == {
        "StringEquals": {"aws:PrincipalAccount": account},
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [TIER_KEY]},
        "Null": {"dynamodb:LeadingKeys": "false"},
    }
    instructions = proxy["Resources"]["ProxyToCoreIngress"]["Properties"]
    assert instructions["SourceSecurityGroupId"] == {"Ref": "CustomerProxySecurityGroupId"}
    assert instructions["GroupId"] == {"Ref": "CustomerCoreApiSecurityGroupId"}
    assert instructions["FromPort"] == instructions["ToPort"] == {"Ref": "CustomerCoreApiPort"}


if __name__ == "__main__":
    synth, baseline, account = sys.argv[1:]

    def read(directory, stack):
        return json.loads((Path(directory) / f"Foodtech{stack}-dev.template.json").read_text())

    verify_runtime(read(synth, "CustomerCoreRuntime"), account)
    verify_network(read(synth, "AiClaimPrivateFoundation"), read(baseline, "AiClaimPrivateFoundation"),
                   read(synth, "CustomerWebRuntime"), account)
