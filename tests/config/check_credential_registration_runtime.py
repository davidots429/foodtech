"""Check the standalone registration service and its two TLS stores."""

import json
from pathlib import Path
import re
import sys

from check_ai_claim_intake_tls import verify as verify_tls_pair


def verify_runtime(template, account):
    region = "ap-southeast-2"
    resources = template["Resources"]
    assert sorted(r["Type"] for r in resources.values() if r["Type"] != "AWS::CDK::Metadata") == [
        "AWS::ECS::Service", "AWS::ECS::TaskDefinition", "AWS::IAM::Policy", "AWS::IAM::Role",
        "AWS::Logs::LogGroup", "AWS::ServiceDiscovery::Service",
    ]
    task = resources["RegistrationTask"]["Properties"]
    assert task["TaskRoleArn"] == {"Ref": "CredentialRegistrationTaskRoleArn"}
    params = template["Parameters"]
    image = f"{account}.dkr.ecr.{region}.amazonaws.com/foodtech/credential-registration"
    assert re.fullmatch(params["RegistrationImageUri"]["AllowedPattern"], image + "@sha256:" + "a" * 64)
    assert not re.fullmatch(params["RegistrationImageUri"]["AllowedPattern"], image + ":latest")
    role = f"arn:aws:iam::{account}:role/FoodtechCredentialVault-d-CredentialRegistrationTas-Sample000012"
    assert re.fullmatch(params["CredentialRegistrationTaskRoleArn"]["AllowedPattern"], role)
    assert not re.fullmatch(params["CredentialRegistrationTaskRoleArn"]["AllowedPattern"], role.replace("Registration", "Gateway"))
    container, = task["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "RegistrationImageUri"}
    assert container["User"] == "10001:10001" and container["ReadonlyRootFilesystem"] is True
    assert container["Privileged"] is False and container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
    assert task["Volumes"] == [{"Name": "tls"}]
    assert container["MountPoints"] == [{"SourceVolume": "tls", "ContainerPath": "/run/foodtech-tls", "ReadOnly": False}]
    assert container["PortMappings"] == [{"ContainerPort": 8444, "Protocol": "tcp"}]
    assert "127.0.0.1', 8444" in container["HealthCheck"]["Command"][-1]
    env = {entry["Name"]: entry["Value"] for entry in container["Environment"]}
    assert env["TMPDIR"] == "/run/foodtech-tls"
    assert env["FOODTECH_REGISTRATION_BIND_HOST"] == "0.0.0.0" and env["FOODTECH_REGISTRATION_PORT"] == "8444"
    assert env["FOODTECH_PRINCIPAL_PROVISIONING_ENABLED"] == "true"
    assert env["FOODTECH_CREDENTIAL_VAULT_TABLE"] == "foodtech-ai-credential-vault-dev"
    assert env["FOODTECH_AI_REGISTRY_TABLE"] == "foodtech-ai-execution-registry-dev"
    assert env["FOODTECH_AUTH_TABLE"] == "foodtech-auth-sessions-dev"
    arn, version = {"Ref": "RegistrationTlsMaterialArn"}, {"Ref": "RegistrationTlsVersionId"}
    assert {s["Name"]: s["ValueFrom"] for s in container["Secrets"]} == {
        "FOODTECH_TLS_" + name + "_PEM": {"Fn::Join": ["", [arn, ":" + name.lower() + "_pem::", version]]}
        for name in ("SERVER_CERT", "SERVER_KEY", "BUSINESS_CA")
    }
    service = resources["RegistrationService"]["Properties"]
    assert service["DesiredCount"] == {"Ref": "DesiredCount"} and service["EnableExecuteCommand"] is False
    desired = template["Parameters"]["DesiredCount"]
    assert (desired["Type"], desired["Default"], set(desired["AllowedValues"])) == ("Number", 0, {"0", "1"})
    assert service["PlatformVersion"] == "1.4.0" and "LoadBalancers" not in service
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED",
        "Subnets": [{"Ref": "IntakeSubnetId"}],
        "SecurityGroups": [{"Ref": "CredentialRegistrationSecurityGroupId"}],
    }
    assert service["ServiceRegistries"] == [{"RegistryArn": {"Fn::GetAtt": ["RegistrationRecords", "Arn"]}}]
    records = resources["RegistrationRecords"]["Properties"]
    assert records["Name"] == "registration" and records["NamespaceId"] == {"Ref": "ClaimNamespaceId"}
    assert template["Outputs"]["CredentialRegistrationOrigin"]["Value"] == "https://registration.ai-claim.foodtech.internal:8444"

    execution = task["ExecutionRoleArn"]["Fn::GetAtt"][0]
    trust, = resources[execution]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {
        "StringEquals": {"aws:SourceAccount": account},
        "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{region}:{account}:*"},
    }
    policy, = [r["Properties"] for r in resources.values() if r["Type"] == "AWS::IAM::Policy"]
    assert policy["Roles"] == [{"Ref": execution}]
    statements = policy["PolicyDocument"]["Statement"]
    assert [(statement["Action"], statement["Resource"]) for statement in statements] == [
        ("ecr:GetAuthorizationToken", "*"),
        (["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
         f"arn:aws:ecr:{region}:{account}:repository/foodtech/credential-registration"),
        (["logs:CreateLogStream", "logs:PutLogEvents"],
         f"arn:aws:logs:{region}:{account}:log-group:/foodtech/dev/credential-registration:log-stream:app/registration/*"),
        ("secretsmanager:GetSecretValue", arn),
        ("kms:Decrypt", {"Ref": "RegistrationTlsKeyArn"}),
    ]
    assert all(s["Condition"]["StringEquals"]["aws:RequestedRegion"] == region for s in statements)
    assert statements[3]["Condition"]["StringEquals"]["secretsmanager:VersionId"] == version
    assert statements[4]["Condition"]["StringEquals"] == {
        "aws:RequestedRegion": region, "kms:ViaService": f"secretsmanager.{region}.amazonaws.com",
        "kms:EncryptionContext:SecretARN": arn, "kms:EncryptionContext:SecretVersionId": version,
    }


if __name__ == "__main__":
    runtime, tls, account = sys.argv[1:]
    verify_runtime(json.loads(Path(runtime).read_text()), account)
    verify_tls_pair(json.loads(Path(tls).read_text()), account, {
        "foodtech/credential-registration-dev/tls", "foodtech/customer-core-registration-dev/tls",
    })
