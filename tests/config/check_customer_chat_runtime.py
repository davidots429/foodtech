"""Check opt-in chat task isolation and the three independent TLS consumers."""

import json
from pathlib import Path
import sys


def resources(template, resource_type):
    return [item["Properties"] for item in template["Resources"].values() if item["Type"] == resource_type]


def ref(name):
    return {"Ref": name}


def secret_refs(container):
    return {item["Name"]: item["ValueFrom"]["Fn::Join"][1] for item in container["Secrets"]}


def check_secret_fields(container, parameter, prefix, fields):
    for variable, json_field in fields.items():
        assert secret_refs(container)[f"FOODTECH_CUSTOMER_CHAT_{prefix}{variable}_PEM"] == [
            ref(f"{parameter}TlsBundleArn"), f":{json_field}::", ref(f"{parameter}TlsVersionId"),
        ]


def check_runtime(foundation, core, chat):
    statements = [statement for policy in resources(chat, "AWS::IAM::Policy")
                  for statement in policy["PolicyDocument"]["Statement"]]
    client = {"SERVER_CERT": "server_cert_pem", "CLIENT_CERT": "client_cert_pem", "CLIENT_KEY": "client_key_pem"}
    server = {"SERVER_CERT": "server_cert_pem", "SERVER_KEY": "server_key_pem",
              "CLIENT_CA": "client_ca_pem", "CLIENT_CERT": "client_cert_pem"}
    core_container, = resources(core, "AWS::ECS::TaskDefinition")[0]["ContainerDefinitions"]
    core_variables = {item["Name"]: item["Value"] for item in core_container["Environment"]}
    assert core_variables["FOODTECH_CUSTOMER_CHAT_URL"] == "https://chat-gateway.ai-claim.foodtech.internal:8449"
    assert core_variables["FOODTECH_CUSTOMER_CHAT_ENABLED"] == "true"
    assert core_variables["FOODTECH_PRIVATE_REGISTRATION_ENABLED"] == "true"
    check_secret_fields(core_container, "CustomerCoreChat", "", client)
    assert len(core_container["Secrets"]) == 6

    task, = resources(chat, "AWS::ECS::TaskDefinition")
    service, = resources(chat, "AWS::ECS::Service")
    dns, = resources(chat, "AWS::ServiceDiscovery::Service")
    container, = task["ContainerDefinitions"]
    variables = {item["Name"]: item["Value"] for item in container["Environment"]}
    assert task["TaskRoleArn"] != task["ExecutionRoleArn"]
    assert variables["FOODTECH_SERVICE"] == "customer-chat-gateway"
    assert variables["FOODTECH_CUSTOMER_CHAT_INFERENCE_ORIGIN"] == "https://chat-inference.ai-claim.foodtech.internal:8450"
    assert variables["FOODTECH_FREE_TRIAL_MONTHLY_USD"] == "0"
    assert container["PortMappings"] == [{"ContainerPort": 8449, "Protocol": "tcp"}]
    assert container["ReadonlyRootFilesystem"] and not container["Privileged"]
    assert container["User"] == "10001:10001"
    assert len(container["Secrets"]) == 7
    check_secret_fields(container, "ChatGateway", "", server)
    check_secret_fields(container, "ChatGatewayInference", "INFERENCE_", client)
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"]["AssignPublicIp"] == "DISABLED"
    assert service["DesiredCount"] == ref("DesiredCount") and chat["Parameters"]["DesiredCount"]["Default"] == 0
    assert service["PlatformVersion"] == "1.4.0" and service["EnableExecuteCommand"] is False
    assert dns["Name"] == "chat-gateway"
    assert not resources(chat, "AWS::EC2::Instance")

    ddb = [item for item in statements if "dynamodb:" in str(item["Action"])]
    assert len(ddb) == 11
    projection_contract = json.loads((Path(__file__).resolve().parents[2] /
        "packages/contracts/src/foodtech_contracts/customer_chat_registry_read.json").read_text())
    read_keys = {
        ("CHATEXEC#????????-????-????-????-????????????",): "EXEC",
        ("CHATACTIVE#????????-????-????-????-????????????",): "ACTIVE",
        ("MODEL#llama3.1:8b",): "MODEL",
        ("LIMIT#????-??#TENANT#????????-????-????-????-????????????",): "TENANT_LIMIT",
        ("LIMIT#????-??#PROVIDER#ollama", "LIMIT#????-??#PROJECT#GLOBAL"): "SHARED_LIMIT",
    }
    observed_reads = set()
    for item in ddb:
        assert item["Resource"].endswith(("foodtech-ai-execution-registry-dev", "foodtech-auth-sessions-dev"))
        condition = item["Condition"]
        keys = condition["ForAllValues:StringLike"]["dynamodb:LeadingKeys"]
        if item["Action"] == "dynamodb:GetItem":
            scope = read_keys[tuple(keys)]
            assert scope not in observed_reads
            observed_reads.add(scope)
            assert condition["Null"] == {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false",
                                         "dynamodb:EnclosingOperation": "true"}
            assert condition["StringEquals"]["dynamodb:Select"] == "SPECIFIC_ATTRIBUTES"
            attributes = condition["ForAllValues:StringEquals"]["dynamodb:Attributes"]
            assert attributes == projection_contract[scope] and "response_text" not in attributes
        elif item["Action"] == "dynamodb:UpdateItem" and read_keys.get(tuple(keys)) == "TENANT_LIMIT":
            assert condition["Null"] == {"dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false"}
            assert condition["ForAllValues:StringEquals"]["dynamodb:Attributes"] == [
                "pk", "sk", "version", "remaining_usd", "calls_remaining", "period", "origin",
            ]
        else:
            assert condition["Null"] == {"dynamodb:LeadingKeys": "false"}
        assert all(key.startswith(("CHATEXEC#", "CHATACTIVE#", "MODEL#llama3.1:8b", "LIMIT#????-??#", "USER#")) for key in keys)
        if item["Resource"].endswith("foodtech-auth-sessions-dev"):
            assert item["Action"] == "dynamodb:ConditionCheckItem" and keys == ["USER#????????-????-????-????-????????????"]
        if any(op in str(item["Action"]) for op in ("PutItem", "UpdateItem", "DeleteItem")):
            assert item["Condition"]["StringEquals"]["dynamodb:EnclosingOperation"] == "TransactWriteItems"
            assert all(key.startswith(("CHATEXEC#", "CHATACTIVE#", "LIMIT#????-??#TENANT#")) for key in keys)
    assert observed_reads == set(read_keys.values())
    assert set(item["Condition"]["StringEquals"]["secretsmanager:VersionId"]["Ref"]
               for item in statements if item["Action"] == "secretsmanager:GetSecretValue") == {
        "ChatGatewayTlsVersionId", "ChatGatewayInferenceTlsVersionId",
    }

    dns_host, = [item for item in resources(foundation, "AWS::Route53::RecordSet")
                 if item["Name"] == "chat-inference.ai-claim.foodtech.internal."]
    assert dns_host["ResourceRecords"] == [ref("CustomerChatInferencePrivateIp")] and dns_host["Type"] == "A"
    gateway_sg = foundation["Outputs"]["CustomerChatGatewaySecurityGroupId"]["Value"]
    core_sg = foundation["Outputs"]["CustomerCoreApiSecurityGroupId"]["Value"]
    egress = [item for item in resources(foundation, "AWS::EC2::SecurityGroupEgress") if item["GroupId"] == gateway_sg]
    ingress = resources(foundation, "AWS::EC2::SecurityGroupIngress")
    assert len(egress) == 4
    to_host, = [item for item in egress if item["FromPort"] == 8450]
    assert to_host["CidrIp"] == {"Fn::Join": ["", [ref("CustomerChatInferencePrivateIp"), "/32"]]}
    assert all(item["FromPort"] in (443, 8450) and item.get("CidrIp") != "0.0.0.0/0" for item in egress)
    to_gateway, = [item for item in ingress if item["GroupId"] == gateway_sg]
    assert to_gateway["FromPort"] == 8449 and to_gateway["SourceSecurityGroupId"] == core_sg
    to_relay, = [item for item in ingress if item["GroupId"] == ref("CustomerChatInferenceHostSecurityGroupId")]
    assert to_relay["FromPort"] == 8450 and to_relay["SourceSecurityGroupId"] == gateway_sg

    endpoints = resources(foundation, "AWS::EC2::VPCEndpoint")
    secrets, = [endpoint for endpoint in endpoints if "secretsmanager" in endpoint["ServiceName"]]
    versions = {item["Condition"]["StringEquals"]["secretsmanager:VersionId"]["Ref"]
                for item in secrets["PolicyDocument"]["Statement"]
                if "secretsmanager:VersionId" in item["Condition"]["StringEquals"]}
    assert versions == {"CustomerCoreChatTlsVersionId", "ChatGatewayTlsVersionId", "ChatGatewayInferenceTlsVersionId"}


if __name__ == "__main__":
    check_runtime(*(json.loads(Path(path).read_text()) for path in sys.argv[1:]))
