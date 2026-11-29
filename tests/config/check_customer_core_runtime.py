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
TIER_SUBMISSION_ATTRIBUTES = [
    "pk", "sk", "subject", "application_id", "business_name", "business_number_last4",
    "status", "tier", "version", "submitted_at", "queue_status", "queue_sort",
]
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
    assert service["DesiredCount"] == {"Ref": "DesiredCount"} and service["EnableExecuteCommand"] is False
    desired = template["Parameters"]["DesiredCount"]
    assert (desired["Type"], desired["Default"], set(desired["AllowedValues"])) == ("Number", 0, {"0", "1"})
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
        ("ConditionCheckItem", [ENROLLMENT_KEY, USER_KEY], AUTH_TABLE),
        ("UpdateItem", [USER_KEY], AUTH_TABLE),
        ("GetItem", [TIER_KEY], TIER_TABLE),
        ("UpdateItem", [TIER_KEY], TIER_TABLE),
    ]
    assert len(business) == len(expected_dynamo) + 2
    for statement, (actions, keys, table) in zip(business, expected_dynamo):
        action = [f"dynamodb:{a}" for a in actions] if isinstance(actions, list) else f"dynamodb:{actions}"
        assert statement["Action"] == action
        assert statement["Resource"] == f"arn:aws:dynamodb:{REGION}:{account}:table/{table}"
        assert statement["Condition"]["ForAllValues:StringLike"] == {"dynamodb:LeadingKeys": keys}
        assert statement["Condition"]["Null"]["dynamodb:LeadingKeys"] == "false"
    assert "dynamodb:EnclosingOperation" not in business[3]["Condition"]["StringEquals"]
    assert business[4]["Condition"]["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
    for statement in business[3:5]:
        assert statement["Condition"]["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
    assert business[4]["Condition"]["ForAllValues:StringEquals"] == {"dynamodb:Attributes": ["pk", "epoch"]}
    assert business[4]["Condition"]["Null"]["dynamodb:Attributes"] == "false"
    assert business[6]["Condition"] == {
        "StringEquals": {"aws:RequestedRegion": REGION, "dynamodb:EnclosingOperation": "TransactWriteItems"},
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [TIER_KEY]},
        "ForAllValues:StringEquals": {"dynamodb:Attributes": TIER_SUBMISSION_ATTRIBUTES},
        "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"},
        "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"},
    }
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
        "StringEquals": {"aws:PrincipalAccount": account, "aws:RequestedRegion": REGION, **KMS_CONTEXT},
        "Null": {"kms:EncryptionContext:session_hash": "false"},
        "ArnEquals": {"aws:PrincipalArn": {"Ref": "CustomerCoreBusinessRoleArn"}},
    }
    old_dynamo, new_dynamo = statements("VpcClaimTables")
    assert new_dynamo[:-2] == old_dynamo
    read_tier, submit_tier = new_dynamo[-2:]
    tier_arn = f"arn:aws:dynamodb:{REGION}:{account}:table/{TIER_TABLE}"
    assert read_tier["Action"] == "dynamodb:GetItem" and read_tier["Resource"] == tier_arn
    assert read_tier["Condition"] == {
        "StringEquals": {"aws:PrincipalAccount": account, "aws:RequestedRegion": REGION},
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["TENANT#*"]},
        "Null": {"dynamodb:LeadingKeys": "false"},
        "ArnEquals": {"aws:PrincipalArn": {"Ref": "CustomerCoreBusinessRoleArn"}},
    }
    assert submit_tier["Action"] == "dynamodb:UpdateItem" and submit_tier["Resource"] == tier_arn
    read_conditions = read_tier["Condition"]
    assert submit_tier["Condition"] == {
        **read_conditions,
        "StringEquals": {**read_conditions["StringEquals"], "dynamodb:EnclosingOperation": "TransactWriteItems"},
        "ForAllValues:StringEquals": {"dynamodb:Attributes": TIER_SUBMISSION_ATTRIBUTES},
        "Null": {**read_conditions["Null"], "dynamodb:Attributes": "false"},
        "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"},
    }
    instructions = proxy["Resources"]["ProxyToCoreIngress"]["Properties"]
    assert instructions["SourceSecurityGroupId"] == {"Ref": "CustomerProxySecurityGroupId"}
    assert instructions["GroupId"] == {"Ref": "CustomerCoreApiSecurityGroupId"}
    assert instructions["FromPort"] == instructions["ToPort"] == {"Ref": "CustomerCoreApiPort"}


def verify_registration_runtime(template, baseline, account):
    resources, previous = template["Resources"], baseline["Resources"]
    assert resources.keys() == previous.keys()
    task = resources["CoreTask"]["Properties"]
    original = previous["CoreTask"]["Properties"]
    assert task["Volumes"] == [{"Name": "tls"}]
    assert {k: v for k, v in task.items() if k not in {"Volumes", "ContainerDefinitions"}} == {
        k: v for k, v in original.items() if k != "ContainerDefinitions"
    }
    container, = task["ContainerDefinitions"]
    old_container, = original["ContainerDefinitions"]
    assert container["MountPoints"] == [
        {"SourceVolume": "tls", "ContainerPath": "/run/foodtech-tls", "ReadOnly": False},
    ]
    assert container["Environment"] == old_container["Environment"] + [
        {"Name": "FOODTECH_PRIVATE_REGISTRATION_ENABLED", "Value": "true"},
    ]
    assert {k: v for k, v in container.items() if k not in {"Secrets", "MountPoints", "Environment"}} == {
        k: v for k, v in old_container.items() if k != "Environment"
    }
    secret = {"Ref": "CustomerCoreRegistrationTlsMaterialArn"}
    version = {"Ref": "CustomerCoreRegistrationTlsVersionId"}
    key = {"Ref": "CustomerCoreRegistrationTlsKeyArn"}
    fields = {
        "FOODTECH_REGISTRATION_PINNED_SERVER_CERT_PEM": "server_cert_pem",
        "FOODTECH_REGISTRATION_CORE_CLIENT_CERT_PEM": "client_cert_pem",
        "FOODTECH_REGISTRATION_CORE_CLIENT_KEY_PEM": "client_key_pem",
    }
    assert container["Secrets"] == [
        {"Name": name, "ValueFrom": {"Fn::Join": ["", [secret, f":{field}::", version]]}}
        for name, field in fields.items()
    ]
    policy_id, = [name for name in resources if name.startswith("ExecutionRoleDefaultPolicy")]
    execution = resources[policy_id]["Properties"]["PolicyDocument"]["Statement"]
    old_execution = previous[policy_id]["Properties"]["PolicyDocument"]["Statement"]
    assert execution[:-2] == old_execution
    assert execution[-2:] == [
        {"Action": "secretsmanager:GetSecretValue", "Effect": "Allow", "Resource": secret, "Condition": {
            "StringEquals": {"aws:RequestedRegion": REGION, "secretsmanager:VersionId": version},
        }},
        {"Action": "kms:Decrypt", "Effect": "Allow", "Resource": key, "Condition": {
            "StringEquals": {
                "aws:RequestedRegion": REGION, "kms:ViaService": f"secretsmanager.{REGION}.amazonaws.com",
                "kms:EncryptionContext:SecretARN": secret, "kms:EncryptionContext:SecretVersionId": version,
            },
        }},
    ]
    assert {k for k in resources if resources[k] != previous[k]} == {"CoreTask", policy_id}
    pattern = template["Parameters"][secret["Ref"]]["AllowedPattern"]
    prefix = f"arn:aws:secretsmanager:{REGION}:{account}:secret:foodtech/"
    assert re.fullmatch(pattern, prefix + "customer-core-registration-dev/tls-aB01xy")
    assert not re.fullmatch(pattern, prefix + "credential-registration-dev/tls-aB01xy")
    after = template["Rules"]["CoreRuntimeInputs"]["Assertions"]
    before = baseline["Rules"]["CoreRuntimeInputs"]["Assertions"]
    assert after[:-1] == before
    assert after[-1]["Assert"] == {"Fn::Not": [{"Fn::Equals": [{"Ref": "AuthRefreshKeyArn"}, key]}]}


def verify_registration_network(template, baseline, account):
    resources, previous = template["Resources"], baseline["Resources"]
    role_pattern = template["Parameters"]["CredentialRegistrationTaskRoleArn"]["AllowedPattern"]
    assert re.fullmatch(role_pattern, f"arn:aws:iam::{account}:role/FoodtechCredentialVault-d-CredentialRegistrationTas-Abcdef123456")
    assert not re.fullmatch(role_pattern, f"arn:aws:iam::{account}:role/FoodtechCredentialVault-d-AiGatewayTaskRole-Abcdef123456")
    assert previous.keys() <= resources.keys()
    extra = [resources[key] for key in resources.keys() - previous.keys()]
    assert Counter(r["Type"] for r in extra) == {
        "AWS::EC2::SecurityGroup": 1, "AWS::EC2::SecurityGroupIngress": 2, "AWS::EC2::SecurityGroupEgress": 4,
    }
    registration = template["Outputs"]["CredentialRegistrationSecurityGroupId"]["Value"]
    core = template["Outputs"]["CustomerCoreApiSecurityGroupId"]["Value"]
    endpoints = template["Outputs"]["EndpointSecurityGroupId"]["Value"]
    assert "SecurityGroupIngress" not in resources["CredentialRegistration"]["Properties"]
    ingress = [r["Properties"] for r in extra if r["Type"] == "AWS::EC2::SecurityGroupIngress"]
    assert {(str(r["SourceSecurityGroupId"]), str(r["GroupId"]), r["FromPort"]) for r in ingress} == {
        (str(core), str(registration), 8444), (str(registration), str(endpoints), 443),
    }
    egress = [r["Properties"] for r in extra if r["Type"] == "AWS::EC2::SecurityGroupEgress"]
    assert all(r["IpProtocol"] == "tcp" and r["FromPort"] == r["ToPort"] for r in ingress + egress)
    assert all("CidrIp" not in r and "CidrIpv6" not in r for r in ingress + egress)
    assert {(str(r["GroupId"]), str(r.get("DestinationSecurityGroupId")), r["FromPort"])
            for r in egress if "DestinationSecurityGroupId" in r} == {
        (str(core), str(registration), 8444), (str(registration), str(endpoints), 443),
    }
    assert {r["DestinationPrefixListId"]["Ref"] for r in egress if "DestinationPrefixListId" in r} == {
        "S3PrefixListId", "DynamoDbPrefixListId",
    }
    assert all(r["GroupId"] == registration and r["FromPort"] == 443 for r in egress if "DestinationPrefixListId" in r)
    changed = {key: (item["Properties"], resources[key]["Properties"])
               for key, item in previous.items() if item != resources[key]}
    assert len(changed) == 6
    for before, after in changed.values():
        assert {k: v for k, v in before.items() if k != "PolicyDocument"} == {
            k: v for k, v in after.items() if k != "PolicyDocument"
        }

    def statements(service):
        properties, = [p for key, p in changed.items() if key.startswith(service)]
        return [p["PolicyDocument"]["Statement"] for p in properties]

    for service, index, suffixes in [
        ("VpcEcrApi", 1, [f"arn:aws:ecr:{REGION}:{account}:repository/foodtech/credential-registration"]),
        ("VpcEcrDocker", 0, [f"arn:aws:ecr:{REGION}:{account}:repository/foodtech/credential-registration"]),
        ("VpcLogs", 0, [f"arn:aws:logs:{REGION}:{account}:log-group:/foodtech/dev/credential-registration"
                         ":log-stream:app/registration/*"]),
        ("VpcSecrets", 0, [{"Ref": "RegistrationTlsMaterialArn"}, {"Ref": "CustomerCoreRegistrationTlsMaterialArn"}]),
    ]:
        before, after = statements(service)
        assert after == [item if i != index else {**item, "Resource": item["Resource"] + suffixes}
                         for i, item in enumerate(before)]
    before, after = statements("VpcKms")
    assert after[:-4] == before
    assert [(item["Action"], item["Resource"]) for item in after[-4:]] == [
        ("kms:GenerateDataKey", {"Ref": "CredentialVaultKeyArn"}),
        ("kms:GetPublicKey", {"Ref": "CredentialTransferKeyArn"}),
        ("kms:Decrypt", {"Ref": "CredentialTransferKeyArn"}),
        ("kms:GenerateMac", {"Ref": "CredentialPseudonymKeyArn"}),
    ]
    before, dynamo = statements("VpcClaimTables")
    write, = [item for item in dynamo if item not in before]
    role = {"aws:PrincipalAccount": account, "aws:PrincipalArn": {"Ref": "CredentialRegistrationTaskRoleArn"}}
    assert [item for item in dynamo if item != write] == before
    assert write["Action"] == "dynamodb:PutItem"
    assert write["Resource"] == f"arn:aws:dynamodb:{REGION}:{account}:table/foodtech-ai-credential-vault-dev"
    assert write["Condition"] == {
        "StringEquals": {**role, "dynamodb:EnclosingOperation": "TransactWriteItems"},
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["CREDENTIAL#*"]},
        "Null": {"dynamodb:LeadingKeys": "false"},
    }
    conditions = [item["Condition"]["StringEquals"] for item in after[-4:]]
    assert conditions == [
        {**role, "kms:EncryptionContext:purpose": "EXTERNAL_AI_CREDENTIAL", "kms:EncryptionContext:environment": "dev"},
        role, {**role, "kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256"}, role,
    ]


def verify_access_only(template, promotion):
    def physical_resources(source):
        return {key: value for key, value in source["Resources"].items() if value["Type"] != "AWS::CDK::Metadata"}

    access = physical_resources(template)
    service = physical_resources(promotion)
    assert Counter(resource["Type"] for resource in access.values()) == {
        "AWS::IAM::Role": 2, "AWS::IAM::Policy": 2, "AWS::Logs::LogGroup": 1,
    }
    assert service.keys() - access.keys() == {"CoreTask", "CoreRecords", "CoreService"}
    assert {key: service[key] for key in access} == access
    assert service["CoreService"]["Properties"]["DesiredCount"] == {"Ref": "DesiredCount"}
    assert service["CoreService"]["Properties"]["TaskDefinition"] == {"Ref": "CoreTask"}
    assert template["Metadata"]["AWSToolsMetrics"]["AWSAgentToolkit"] == "aws-cloudformation@3"
    role, = [key for key in access if key.startswith("BusinessRole") and access[key]["Type"] == "AWS::IAM::Role"]
    arn = {"Value": {"Fn::GetAtt": [role, "Arn"]}}
    assert template["Outputs"] == {"CustomerCoreBusinessRoleArn": arn}
    assert promotion["Outputs"]["CustomerCoreBusinessRoleArn"] == arn
    assert template.get("Rules", {}) == {
        key: rule for key, rule in promotion.get("Rules", {}).items() if key == "CheckBootstrapVersion"
    }
    parameters = template["Parameters"]
    assert set(parameters) - {"BootstrapVersion"} == {"UserPoolId", "AuthRefreshKeyArn"}
    assert parameters == {key: promotion["Parameters"][key] for key in parameters}
    log, = (resource for resource in access.values() if resource["Type"] == "AWS::Logs::LogGroup")
    assert log["DeletionPolicy"] == log["UpdateReplacePolicy"] == "Retain"
    assert log["Properties"]["RetentionInDays"] == 7
    for resource in access.values():
        if resource["Type"] == "AWS::IAM::Policy":
            for statement in resource["Properties"]["PolicyDocument"]["Statement"]:
                actions = statement["Action"]
                assert not any(action.startswith("secretsmanager:") for action in
                               ([actions] if isinstance(actions, str) else actions))


def read(directory, stack):
    return json.loads((Path(directory) / f"Foodtech{stack}-dev.template.json").read_text())


def verify_withdrawal(base, enabled, account):
    assert base["Parameters"] == enabled["Parameters"] and base["Outputs"] == enabled["Outputs"]
    original, revised = base["Resources"], enabled["Resources"]
    assert set(original) == set(revised)
    policy_id, = [key for key in original if key.startswith("BusinessRoleDefaultPolicy")]
    assert {key for key in original if original[key] != revised[key]} == {policy_id, "CoreTask"}
    before = original[policy_id]["Properties"]["PolicyDocument"]["Statement"]
    after = revised[policy_id]["Properties"]["PolicyDocument"]["Statement"]
    added, = [entry for entry in after if entry not in before]
    assert [entry for entry in after if entry != added] == before
    assert added == {
        "Action": "dynamodb:UpdateItem", "Effect": "Allow",
        "Resource": f"arn:aws:dynamodb:ap-southeast-2:{account}:table/{AUTH_TABLE}",
        "Condition": {
            "StringEquals": {"aws:RequestedRegion": "ap-southeast-2"},
            "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [USER_KEY]},
            "ForAllValues:StringEquals": {"dynamodb:Attributes": [
                "pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id",
                "withdrawal_requested_at", "withdrawal_deadline", "withdrawal_epoch", "withdrawal_dispatch_state",
            ]},
            "Null": {
                "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false", "dynamodb:EnclosingOperation": "true",
            },
            "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"},
        },
    }
    before_env = original["CoreTask"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    after_env = revised["CoreTask"]["Properties"]["ContainerDefinitions"][0]["Environment"]
    flag = {"Name": "FOODTECH_ACCOUNT_WITHDRAWAL_ENABLED", "Value": "true"}
    assert flag not in before_env and flag in after_env
    after_env.remove(flag)
    assert original["CoreTask"] == revised["CoreTask"]


if __name__ == "__main__" and sys.argv[1] == "--access-only":
    source, promotion = sys.argv[2:]
    verify_access_only(read(source, "CustomerCoreRuntime"), read(promotion, "CustomerCoreRuntime"))
elif __name__ == "__main__" and sys.argv[1] == "--withdrawal":
    base, enabled, account = sys.argv[2:]
    verify_withdrawal(read(base, "CustomerCoreRuntime"), read(enabled, "CustomerCoreRuntime"), account)
elif __name__ == "__main__":
    synth, baseline, account, *registration = sys.argv[1:]

    verify_runtime(read(synth, "CustomerCoreRuntime"), account)
    verify_network(read(synth, "AiClaimPrivateFoundation"), read(baseline, "AiClaimPrivateFoundation"),
                   read(synth, "CustomerWebRuntime"), account)
    if registration:
        registration_synth, = registration
        verify_registration_runtime(read(registration_synth, "CustomerCoreRuntime"),
                                    read(synth, "CustomerCoreRuntime"), account)
        verify_registration_network(read(registration_synth, "AiClaimPrivateFoundation"),
                                    read(synth, "AiClaimPrivateFoundation"), account)
