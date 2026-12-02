"""Check the stopped listener and the Core peer configuration."""
import json
from pathlib import Path
import sys

from check_identity_link_foundation import ACCOUNT, EXECUTION, check as check_foundation


def physical(template, resource_type):
    return [row["Properties"] for row in template["Resources"].values() if row["Type"] == resource_type]


def environment(container):
    return {entry["Name"]: entry["Value"] for entry in container["Environment"]}


def check_bundle(container, template, peer, prefix, fields):
    values = {item["Name"]: item["ValueFrom"] for item in container["Secrets"] if item["Name"].startswith(prefix)}
    assert values == {
        prefix + env + "_PEM": {"Fn::Join": ["", [
            {"Ref": peer + "TlsMaterialArn"}, f":{field}::", {"Ref": peer + "TlsVersionId"},
        ]]} for env, field in fields.items()
    }
    statements = [stmt for policy in physical(template, "AWS::IAM::Policy")
                  for stmt in policy["PolicyDocument"]["Statement"]]
    for action, suffix in (("secretsmanager:GetSecretValue", "MaterialArn"), ("kms:Decrypt", "KeyArn")):
        matches = [stmt for stmt in statements if stmt["Action"] == action and stmt["Resource"] == {"Ref": peer + "Tls" + suffix}]
        assert len(matches) == 1
        assert matches[0]["Condition"]["StringEquals"][
            "secretsmanager:VersionId" if action.startswith("secretsmanager") else "kms:EncryptionContext:SecretVersionId"
        ] == {"Ref": peer + "TlsVersionId"}


def check(listener, core, core_access):
    service, = physical(listener, "AWS::ECS::Service")
    assert listener["Parameters"]["DesiredCount"]["Default"] == 0
    assert service["DesiredCount"] == {"Ref": "DesiredCount"}
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED", "SecurityGroups": [{"Ref": "IdentityLinkSecurityGroupId"}],
        "Subnets": [{"Ref": "IntakeSubnetId"}],
    }
    assert service["PlatformVersion"] == "1.4.0" and service["EnableExecuteCommand"] is False
    record, = physical(listener, "AWS::ServiceDiscovery::Service")
    assert record["Name"] == "identity-link" and record["NamespaceId"] == {"Ref": "ClaimNamespaceId"}
    task, = physical(listener, "AWS::ECS::TaskDefinition")
    assert task["TaskRoleArn"] == f"arn:aws:iam::{ACCOUNT}:role/foodtech-identity-link-task-dev"
    role, = physical(listener, "AWS::IAM::Role")
    assert f"arn:aws:iam::{ACCOUNT}:role/{role['RoleName']}" == EXECUTION
    assert task["ExecutionRoleArn"] == listener["Outputs"]["IdentityLinkExecutionRoleArn"]["Value"]
    container, = task["ContainerDefinitions"]
    assert container["PortMappings"] == [{"ContainerPort": 8451, "Protocol": "tcp"}]
    assert container["ReadonlyRootFilesystem"] and container["User"] == "10001:10001"
    env = environment(container)
    assert env["FOODTECH_SERVICE"] == "identity-link"
    assert env["FOODTECH_IDENTITY_LINK_ROLE_ID"] == {"Ref": "IdentityLinkTaskRoleId"}
    assert env["AWS_STS_REGIONAL_ENDPOINTS"] == "regional"
    check_bundle(container, listener, "IdentityLink", "FOODTECH_IDENTITY_LINK_", {
        "SERVER_CERT": "server_cert_pem", "SERVER_KEY": "server_key_pem",
        "CLIENT_CA": "client_ca_pem", "CLIENT_CERT": "client_cert_pem",
    })
    task, = physical(core, "AWS::ECS::TaskDefinition")
    peer, = task["ContainerDefinitions"]
    env = environment(peer)
    assert env["FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED"] == "true"
    assert env["FOODTECH_CUSTOMER_IDENTITY_LINK_URL"] == "https://identity-link.ai-claim.foodtech.internal:8451"
    check_bundle(peer, core, "CustomerCoreIdentityLink", "FOODTECH_CUSTOMER_IDENTITY_LINK_", {
        "SERVER_CERT": "server_cert_pem", "CLIENT_CERT": "client_cert_pem", "CLIENT_KEY": "client_key_pem",
    })
    assert core_access["Outputs"]["CustomerCoreExecutionRoleArn"] == core["Outputs"]["CustomerCoreExecutionRoleArn"]
    assert not physical(core_access, "AWS::ECS::TaskDefinition")
    assert all("IdentityLinkTls" not in name for name in core_access["Parameters"])


if __name__ == "__main__":
    listener, core, access, base_network, link_network = (json.loads(Path(path).read_text()) for path in sys.argv[1:])
    check(listener, core, access)
    check_foundation(base_network, link_network)
