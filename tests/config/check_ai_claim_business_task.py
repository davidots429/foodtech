"""Verify the exact resource, role and immutable input contract of the private task."""

import json
from pathlib import Path
import re
import sys


def verify(template, account):
    resources = {key: value for key, value in template["Resources"].items() if key != "CDKMetadata"}
    assert sorted(value["Type"] for value in resources.values()) == [
        "AWS::ECS::TaskDefinition", "AWS::IAM::Policy", "AWS::IAM::Policy", "AWS::IAM::Role",
        "AWS::IAM::Role", "AWS::Logs::LogGroup",
    ]
    task, = [value["Properties"] for value in resources.values() if value["Type"] == "AWS::ECS::TaskDefinition"]
    assert task["Family"] == "foodtech-claim-business-api-dev"
    assert task["RequiresCompatibilities"] == ["FARGATE"] and task["NetworkMode"] == "awsvpc"
    assert task["TaskRoleArn"] != task["ExecutionRoleArn"]
    container, = task["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "BusinessImageUri"} and container["User"] == "10001:10001"
    assert container["ReadonlyRootFilesystem"] is True and container["Privileged"] is False
    assert container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
    assert container["MountPoints"] == [{"ContainerPath": "/run/foodtech-tls", "ReadOnly": False, "SourceVolume": "tls"}]
    assert container["PortMappings"] == [{"ContainerPort": 8080, "Protocol": "tcp"}]
    health_check = container["HealthCheck"]["Command"][-1]
    assert "HTTPConnection('127.0.0.1', 8080" in health_check and "'/healthz'" in health_check
    env = {value["Name"]: value["Value"] for value in container["Environment"]}
    assert env["FOODTECH_EXTERNAL_GATEWAY_ENABLED"] == env["FOODTECH_SECURE_COOKIES"] == "true"
    assert env["FOODTECH_EXTERNAL_GATEWAY_URL"] == "https://intake.ai-claim.foodtech.internal:8443"
    assert env["FOODTECH_AUTH_TABLE"] == "foodtech-auth-sessions-dev"
    assert env["FOODTECH_COGNITO_ISSUER"]["Fn::Join"][1][-1] == {"Ref": "UserPoolId"}
    assert {name for name in env if name.startswith((
        "FOODTECH_COGNITO_", "FOODTECH_CUSTOMER_", "FOODTECH_ADMIN_",
    ))} == {"FOODTECH_COGNITO_ISSUER"}
    fields = [
        ("SERVER_CERT", "server_cert_pem"),
        ("CLIENT_CERT", "client_cert_pem"),
        ("CLIENT_KEY", "client_key_pem"),
    ]
    assert container["Secrets"] == [
        {"Name": f"FOODTECH_CLAIM_INTAKE_{name}_PEM", "ValueFrom": {"Fn::Join": ["", [
            {"Ref": "BusinessTlsBundleArn"}, f":{field}::", {"Ref": "BusinessTlsVersion"},
        ]]}}
        for name, field in fields
    ]
    zone = "ap-southeast-2"
    uri = f"{account}.dkr.ecr.{zone}.amazonaws.com/foodtech/business-api"
    patterns = template["Parameters"]
    assert set(patterns) == {
        "BootstrapVersion", "BusinessImageUri", "BusinessTlsBundleArn", "BusinessTlsKeyArn",
        "BusinessTlsVersion", "UserPoolId",
    }
    for name, valid, invalid in (
        ("BusinessImageUri", f"{uri}@sha256:" + "e" * 64, uri + ":latest"),
        ("BusinessTlsVersion", "5afcdf5e-8088-42ce-9fd8-2121fab5593f", "AWSCURRENT"),
        ("BusinessTlsBundleArn",
         f"arn:aws:secretsmanager:{zone}:{account}:secret:foodtech/ai-claim-business-api-dev/tls-abc123",
         f"arn:aws:secretsmanager:{zone}:{account}:secret:foodtech/ai-claim-intake-dev/tls-abc123"),
    ):
        assert "Default" not in patterns[name]
        pattern = patterns[name]["AllowedPattern"]
        assert re.fullmatch(pattern, valid) and not re.fullmatch(pattern, invalid)
    policies = {next(iter(value["Properties"]["Roles"]))["Ref"]: value["Properties"]["PolicyDocument"]["Statement"]
                for value in resources.values() if value["Type"] == "AWS::IAM::Policy"}
    for arn in (task["TaskRoleArn"], task["ExecutionRoleArn"]):
        role = resources[arn["Fn::GetAtt"][0]]["Properties"]
        trust, = role["AssumeRolePolicyDocument"]["Statement"]
        assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
        assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": account},
                                      "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{zone}:{account}:*"}}
        assert "ManagedPolicyArns" not in role
    caller = policies[task["TaskRoleArn"]["Fn::GetAtt"][0]]
    assert {x["Action"] for x in caller} == {"dynamodb:GetItem", "dynamodb:DeleteItem", "cognito-idp:AdminGetUser"}
    for statement in caller:
        if statement["Action"].startswith("dynamodb:"):
            assert statement["Resource"] == f"arn:aws:dynamodb:{zone}:{account}:table/foodtech-auth-sessions-dev"
            condition = statement["Condition"]
            assert condition["Null"] == {"dynamodb:LeadingKeys": "false"}
            if statement["Action"] == "dynamodb:DeleteItem":
                assert condition["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
            else:
                assert "StringEqualsIfExists" not in condition
            keys = condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
            session_key = "CUSTOMER#SESSION#" + "?" * 43
            assert keys == ([session_key] if statement["Action"] == "dynamodb:DeleteItem" else
                            [session_key, "USER#????????-????-????-????-????????????"])
        else:
            assert statement["Resource"]["Fn::Join"][1][-1] == {"Ref": "UserPoolId"}
    agent = policies[task["ExecutionRoleArn"]["Fn::GetAtt"][0]]
    actions = {action: x for x in agent for action in ([x["Action"]] if isinstance(x["Action"], str) else x["Action"])}
    assert set(actions) == {
        "ecr:GetAuthorizationToken", "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer",
        "logs:CreateLogStream", "logs:PutLogEvents", "secretsmanager:GetSecretValue", "kms:Decrypt",
    }
    assert actions["ecr:GetAuthorizationToken"]["Resource"] == "*"
    assert actions["ecr:BatchGetImage"]["Resource"] == f"arn:aws:ecr:{zone}:{account}:repository/foodtech/business-api"
    assert actions["logs:PutLogEvents"]["Resource"].endswith("/foodtech/dev/claim-business-api:log-stream:app/business/*")
    assert actions["secretsmanager:GetSecretValue"]["Resource"] == {"Ref": "BusinessTlsBundleArn"}
    decrypt = actions["kms:Decrypt"]
    assert decrypt["Resource"] == {"Ref": "BusinessTlsKeyArn"}
    assert decrypt["Condition"]["StringEquals"] == {
        "aws:RequestedRegion": zone,
        "kms:ViaService": f"secretsmanager.{zone}.amazonaws.com",
        "kms:EncryptionContext:SecretARN": {"Ref": "BusinessTlsBundleArn"},
    }
    log, = [value for value in resources.values() if value["Type"] == "AWS::Logs::LogGroup"]
    assert log["Properties"]["RetentionInDays"] == 7 and log["DeletionPolicy"] == "Retain"


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
