"""Verify the two stopped administrator task definition contracts."""
import json
from pathlib import Path
import re
import sys


def verify(template, account):
    region = "ap-southeast-2"
    registry = f"{account}.dkr.ecr.{region}.amazonaws.com"
    resources = template["Resources"]
    actual = {key: value for key, value in resources.items() if value["Type"] != "AWS::CDK::Metadata"}
    assert sorted(row["Type"] for row in actual.values()) == sorted([
        "AWS::ECS::TaskDefinition", "AWS::ECS::TaskDefinition",
        "AWS::IAM::Role", "AWS::IAM::Role", "AWS::IAM::Role",
        "AWS::IAM::Policy", "AWS::IAM::Policy", "AWS::IAM::Policy",
        "AWS::Logs::LogGroup", "AWS::Logs::LogGroup",
    ])
    params = template["Parameters"]
    assert params["AdminApiUpstream"]["AllowedValues"] == ["admin-api.ai-claim.foodtech.internal:8080"]
    assert "Default" not in params["AdminApiUpstream"]
    compare_clients = template["Rules"]["SeparateAdminClient"]["Assertions"][0]["Assert"]
    assert compare_clients == {
        "Fn::Not": [{"Fn::Equals": [{"Ref": "AdminClientId"}, {"Ref": "CustomerClientId"}]}]
    }
    tasks = {row["Properties"]["Family"]: row["Properties"]
             for row in resources.values() if row["Type"] == "AWS::ECS::TaskDefinition"}
    roles = {name: row["Properties"] for name, row in actual.items() if row["Type"] == "AWS::IAM::Role"}
    policies = {row["Properties"]["Roles"][0]["Ref"]: row["Properties"]["PolicyDocument"]["Statement"]
                for row in actual.values() if row["Type"] == "AWS::IAM::Policy"}
    execution_roles = set()
    api_role = None
    for name, parameter, repository, family, user, log_group, task_role in (
        ("bff", "AdminApiImageUri", "foodtech/business-api", "foodtech-admin-business-api-dev",
         "10001:10001", "/foodtech/dev/admin-api", True),
        ("web", "AdminWebImageUri", "foodtech/admin-web-dev", "foodtech-admin-web-dev",
         "101:101", "/foodtech/dev/admin-web", False),
    ):
        pattern = params[parameter]["AllowedPattern"]
        assert re.fullmatch(pattern, f"{registry}/{repository}@sha256:" + "a" * 64)
        assert not re.fullmatch(pattern, f"{registry}/{repository}:latest")
        assert not re.fullmatch(pattern, f"{registry}/foodtech/customer-web-dev@sha256:" + "a" * 64)
        task = tasks[family]
        assert (task["Cpu"], task["Memory"], task["NetworkMode"]) == ("256", "512", "awsvpc")
        assert task["RequiresCompatibilities"] == ["FARGATE"]
        assert task["RuntimePlatform"] == {"OperatingSystemFamily": "LINUX", "CpuArchitecture": "X86_64"}
        execution = task["ExecutionRoleArn"]["Fn::GetAtt"][0]
        execution_roles.add(execution)
        assert ("TaskRoleArn" in task) is task_role
        container, = task["ContainerDefinitions"]
        assert container["Name"] == name and container["User"] == user and container["Essential"]
        assert container["Image"] == {"Ref": parameter} and container["ReadonlyRootFilesystem"]
        assert not container["Privileged"] and container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
        assert container["PortMappings"] == [{"ContainerPort": 8080, "Protocol": "tcp"}]
        assert not {"Secrets", "EntryPoint", "Command"} & set(container)
        env = {entry["Name"]: entry["Value"] for entry in container["Environment"]}
        if task_role:
            api_role = task["TaskRoleArn"]["Fn::GetAtt"][0]
            assert not {"MountPoints", "Volumes"} & (set(container) | set(task))
            assert env == {
                "FOODTECH_SERVICE": "admin-business-api", "FOODTECH_STAGE": "dev", "FOODTECH_ENVIRONMENT": "dev",
                "FOODTECH_AUTH_TABLE": "foodtech-auth-sessions-dev", "FOODTECH_TIER_TABLE": "foodtech-tier-requests-dev",
                "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "true", "FOODTECH_SECURE_COOKIES": "true",
                "FOODTECH_COGNITO_ISSUER": {"Fn::Join": ["", ["https://cognito-idp.ap-southeast-2.amazonaws.com/",
                                                             {"Ref": "UserPoolId"}]]},
                "FOODTECH_COGNITO_DOMAIN": {"Ref": "CognitoDomain"}, "FOODTECH_ADMIN_CLIENT_ID": {"Ref": "AdminClientId"},
                "FOODTECH_CUSTOMER_CLIENT_ID": {"Ref": "CustomerClientId"}, "FOODTECH_ADMIN_WEB": {"Ref": "AdminWeb"},
                "FOODTECH_AUTH_REFRESH_KEY_ARN": {"Ref": "AdminRefreshKeyArn"}, "PYTHONDONTWRITEBYTECODE": "1",
            }
        else:
            assert env == {"FOODTECH_ADMIN_API_UPSTREAM": {"Ref": "AdminApiUpstream"}}
            assert task["Volumes"] == [{"Name": "proxy-tmp"}]
            assert container["MountPoints"] == [{"ContainerPath": "/tmp", "ReadOnly": False, "SourceVolume": "proxy-tmp"}]
        assert "/healthz" in " ".join(container["HealthCheck"]["Command"])
        assert policies[execution] == [
            allow("ecr:GetAuthorizationToken", "*"),
            allow(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
                  f"arn:aws:ecr:{region}:{account}:repository/{repository}"),
            allow(["logs:CreateLogStream", "logs:PutLogEvents"],
                  f"arn:aws:logs:{region}:{account}:log-group:{log_group}:log-stream:app/{name}/*"),
        ]
    assert len(execution_roles) == 2 and api_role not in execution_roles
    for role in roles.values():
        assert role["AssumeRolePolicyDocument"]["Statement"] == [{
            "Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"},
            "Condition": {"ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{region}:{account}:*"},
                          "StringEquals": {"aws:SourceAccount": account}},
        }]
    for _, resource in actual.items():
        if resource["Type"] == "AWS::Logs::LogGroup":
            assert resource["Properties"]["RetentionInDays"] == 7
            assert resource["DeletionPolicy"] == resource["UpdateReplacePolicy"] == "Retain"

    auth = f"arn:aws:dynamodb:{region}:{account}:table/foodtech-auth-sessions-dev"
    tier = f"arn:aws:dynamodb:{region}:{account}:table/foodtech-tier-requests-dev"
    flow = "ADMIN#FLOW#" + "?" * 43
    session = "ADMIN#SESSION#" + "?" * 43
    user = "USER#?*"
    tenant = "TENANT#?*"
    auth_policy = policies[api_role]
    assert auth_policy == [
        allow("dynamodb:PutItem", auth, keyed(flow)),
        allow("dynamodb:DeleteItem", auth, keyed(flow, equals={"dynamodb:ReturnValues": "ALL_OLD"})),
        allow(["dynamodb:GetItem", "dynamodb:PutItem"], auth, keyed(session)),
        allow("dynamodb:DeleteItem", auth, keyed(session, returns=["NONE", "ALL_OLD"])),
        allow("dynamodb:UpdateItem", auth, keyed(session, returns=["NONE", "ALL_NEW"])),
        allow("dynamodb:GetItem", auth, keyed(
            user, fields=["pk", "epoch", "suspended", "deletion_lock_request", "admin_blocked"])),
        allow("dynamodb:ConditionCheckItem", auth, keyed(user, returns="NONE")),
        allow("dynamodb:Query", tier + "/index/PendingRequests", keyed(
            "REQUESTED", fields=["pk", "sk", "queue_status", "queue_sort", "subject", "application_id"])),
        allow("dynamodb:GetItem", tier, keyed(tenant)),
        allow("dynamodb:PutItem", tier, keyed(
            tenant, equals={"dynamodb:EnclosingOperation": "TransactWriteItems"}, returns="NONE")),
        allow(["cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser"],
              {"Fn::Join": ["", [f"arn:aws:cognito-idp:{region}:{account}:userpool/", {"Ref": "UserPoolId"}]]}),
        allow(["kms:GenerateDataKey", "kms:Decrypt"], {"Ref": "AdminRefreshKeyArn"}, {
            "StringEquals": {
                "aws:RequestedRegion": region, "kms:EncryptionContext:environment": "dev",
                "kms:EncryptionContext:purpose": "COGNITO_REFRESH_TOKEN",
                "kms:EncryptionContext:schema_version": "1", "kms:EncryptionContext:surface": "admin",
            },
            "StringLike": {"kms:EncryptionContext:session_hash": "?" * 64},
        }),
    ]


def allow(action, resource, conditions=None):
    return {"Action": action, "Effect": "Allow", "Resource": resource,
            "Condition": conditions or {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2"}}}


def keyed(key, *, equals=None, returns=None, fields=None):
    return {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": [key]},
        "Null": {"dynamodb:LeadingKeys": "false", **({"dynamodb:Attributes": "false"} if fields else {})},
        "StringEquals": {
            "aws:RequestedRegion": "ap-southeast-2",
            **({"dynamodb:Select": "SPECIFIC_ATTRIBUTES"} if fields else {}), **(equals or {}),
        },
        **({"StringEqualsIfExists": {"dynamodb:ReturnValues": returns}} if returns else {}),
        **({"ForAllValues:StringEquals": {"dynamodb:Attributes": fields}} if fields else {}),
    }


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
