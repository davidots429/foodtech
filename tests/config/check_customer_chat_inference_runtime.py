"""Verify isolated managed inference, pinned model ABI, and narrow startup permissions."""

import ast
import json
from pathlib import Path
import sys


def properties(template, kind):
    return [row["Properties"] for row in template["Resources"].values() if row["Type"] == kind]


def ref(name):
    return {"Ref": name}


def test_inference(foundation, runtime, preload=False):
    task, = properties(runtime, "AWS::ECS::TaskDefinition")
    service, = properties(runtime, "AWS::ECS::Service")
    discovery, = properties(runtime, "AWS::ServiceDiscovery::Service")
    ollama, relay = task["ContainerDefinitions"]
    assert "TaskRoleArn" not in task and task["RequiresCompatibilities"] == ["FARGATE"]
    assert task["RuntimePlatform"] == {"CpuArchitecture": "X86_64", "OperatingSystemFamily": "LINUX"}
    assert (task["Cpu"], task["Memory"]) == ("4096", "12288")
    assert runtime["Parameters"]["DesiredCount"]["Default"] == 0
    assert service["DesiredCount"] == ref("DesiredCount") and service["EnableExecuteCommand"] is False
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED", "SecurityGroups": [ref("CustomerChatInferenceSecurityGroupId")],
        "Subnets": [ref("IntakeSubnetId")],
    }
    assert discovery["Name"] == "chat-inference" and discovery["NamespaceId"] == ref("ClaimNamespaceId")
    assert discovery["DnsConfig"]["DnsRecords"] == [{"TTL": 10, "Type": "A"}]
    assert runtime["Outputs"]["CustomerChatInferenceOrigin"]["Value"] == "https://chat-inference.ai-claim.foodtech.internal:8450"
    assert runtime["Parameters"]["RelayImageUri"]["AllowedPattern"].endswith("/foodtech/ai-gateway@sha256:[a-f0-9]{64}$")
    assert runtime["Parameters"]["OllamaImageUri"]["AllowedPattern"].endswith("/foodtech/tonkatsu-ollama-dev@sha256:[a-f0-9]{64}$")

    for container in task["ContainerDefinitions"]:
        assert container["ReadonlyRootFilesystem"] and not container["Privileged"]
        assert container["LinuxParameters"]["Capabilities"]["Drop"] == ["ALL"]
        assert all(not item["Name"].startswith("AWS_") for item in container["Environment"])
    assert ollama["User"] == "65532:65532" and relay["User"] == "10001:10001"
    assert relay["DependsOn"] == [{"Condition": "HEALTHY", "ContainerName": "ollama"}]
    assert "PortMappings" not in ollama and "Secrets" not in ollama
    assert relay["PortMappings"] == [{"ContainerPort": 8450, "Protocol": "tcp"}]
    environment = {item["Name"]: item["Value"] for item in ollama["Environment"]}
    assert environment["OLLAMA_HOST"] == "127.0.0.1:11434" and environment["OLLAMA_NO_CLOUD"] == "1"
    assert any(item["Name"] == "FOODTECH_SERVICE" and item["Value"] == "customer-chat-inference"
               for item in relay["Environment"])
    relay_environment = {item["Name"]: item["Value"] for item in relay["Environment"]}
    probe = relay["HealthCheck"]
    if preload:
        assert environment["OLLAMA_KEEP_ALIVE"] == "-1"
        assert relay_environment["FOODTECH_CUSTOMER_CHAT_INFERENCE_PRELOAD_ENABLED"] == "true"
        assert probe["Command"] == ["CMD", "python", "-m", "foodtech_ai_gateway.customer_chat_preload"]
        assert probe["StartPeriod"] == 60
    else:
        assert "OLLAMA_KEEP_ALIVE" not in environment
        assert "FOODTECH_CUSTOMER_CHAT_INFERENCE_PRELOAD_ENABLED" not in relay_environment
        assert probe["Command"][:3] == ["CMD", "python", "-c"]
        assert probe["StartPeriod"] == 45
    assert (probe["Interval"], probe["Retries"], probe["Timeout"]) == (15, 3, 5)
    repo = Path(__file__).resolve().parents[2]
    builder = repo / "infra/containers/prepare_tonkatsu_ollama_context.py"
    build_constants = {target.id: node.value.value
                       for node in ast.parse(builder.read_text()).body if isinstance(node, ast.Assign)
                       and isinstance(node.value, ast.Constant) for target in node.targets if isinstance(target, ast.Name)}
    preload_source = repo / "apps/ai-gateway/src/foodtech_ai_gateway/customer_chat_preload.py"
    preload_constants = {target.id: node.value.value
                         for node in ast.parse(preload_source.read_text()).body if isinstance(node, ast.Assign)
                         and isinstance(node.value, ast.Constant) for target in node.targets
                         if isinstance(target, ast.Name)}
    assert preload_constants["MODEL_REGISTRY_MANIFEST_SHA256"] == build_constants["REGISTRY_MANIFEST_SHA256"]
    assert preload_constants["MODEL_BAKED_MANIFEST_SHA256"] == build_constants["MANIFEST_SHA256"]
    health = ollama["HealthCheck"]["Command"][1]
    assert build_constants["MANIFEST_SHA256"] in health
    assert "/opt/foodtech/ollama-models/manifests/registry.ollama.ai/library/llama3.1/8b" in health
    assert "sha256sum -c" in health and "/bin/ollama show llama3.1:8b" in health
    expected_fields = {"SERVER_CERT": "server_cert_pem", "SERVER_KEY": "server_key_pem",
                       "CLIENT_CA": "client_ca_pem", "CLIENT_CERT": "client_cert_pem"}
    assert {item["Name"]: item["ValueFrom"]["Fn::Join"][1] for item in relay["Secrets"]} == {
        f"FOODTECH_CUSTOMER_CHAT_INFERENCE_{name}_PEM": [
            ref("ChatInferenceTlsBundleArn"), f":{field}::", ref("ChatInferenceTlsVersionId"),
        ] for name, field in expected_fields.items()
    }
    execution, = properties(runtime, "AWS::IAM::Role")
    assert execution["RoleName"] == "foodtech-customer-chat-inference-execution-dev"
    policy, = properties(runtime, "AWS::IAM::Policy")
    grants = policy["PolicyDocument"]["Statement"]
    allowed = {"ecr:GetAuthorizationToken", "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage",
               "ecr:GetDownloadUrlForLayer", "logs:CreateLogStream", "logs:PutLogEvents",
               "secretsmanager:GetSecretValue", "kms:Decrypt"}
    assert {action for grant in grants for action in ([grant["Action"]] if isinstance(grant["Action"], str)
                                                     else grant["Action"])} == allowed
    secret, = [grant for grant in grants if grant["Action"] == "secretsmanager:GetSecretValue"]
    assert secret["Resource"] == ref("ChatInferenceTlsBundleArn")
    assert secret["Condition"]["StringEquals"]["secretsmanager:VersionId"] == ref("ChatInferenceTlsVersionId")
    kms, = [grant for grant in grants if grant["Action"] == "kms:Decrypt"]
    context = kms["Condition"]["StringEquals"]
    assert kms["Resource"] == ref("ChatInferenceTlsKeyArn")
    assert context["kms:EncryptionContext:SecretARN"] == ref("ChatInferenceTlsBundleArn")
    assert context["kms:EncryptionContext:SecretVersionId"] == ref("ChatInferenceTlsVersionId")
    assert context["kms:ViaService"] == "secretsmanager.ap-southeast-2.amazonaws.com"

    assert not properties(foundation, "AWS::Route53::RecordSet")
    assert not {"CustomerChatInferencePrivateIp", "CustomerChatInferenceHostSecurityGroupId",
                "CustomerChatHostedZoneId"}.intersection(foundation["Parameters"])
    group = foundation["Outputs"]["CustomerChatInferenceSecurityGroupId"]["Value"]
    gateway = foundation["Outputs"]["CustomerChatGatewaySecurityGroupId"]["Value"]
    in_rules = properties(foundation, "AWS::EC2::SecurityGroupIngress")
    out_rules = properties(foundation, "AWS::EC2::SecurityGroupEgress")
    ingress, = [rule for rule in in_rules if rule["GroupId"] == group]
    egress_gateway, = [rule for rule in out_rules if rule.get("DestinationSecurityGroupId") == group]
    assert ingress["SourceSecurityGroupId"] == gateway and ingress["FromPort"] == ingress["ToPort"] == 8450
    assert egress_gateway["GroupId"] == gateway and egress_gateway["FromPort"] == egress_gateway["ToPort"] == 8450
    startup = [rule for rule in out_rules if rule["GroupId"] == group]
    assert len(startup) == 2 and all(rule["FromPort"] == rule["ToPort"] == 443 for rule in startup)
    assert any(rule.get("DestinationPrefixListId") == ref("S3PrefixListId") for rule in startup)
    startup_group, = [rule["DestinationSecurityGroupId"] for rule in startup if "DestinationSecurityGroupId" in rule]
    endpoints = properties(foundation, "AWS::EC2::VPCEndpoint")
    attached = {endpoint["ServiceName"].removeprefix("com.amazonaws.ap-southeast-2.")
                for endpoint in endpoints if startup_group in endpoint.get("SecurityGroupIds", [])}
    assert attached == {"ecr.api", "ecr.dkr", "logs", "secretsmanager"}
    secrets, = [endpoint for endpoint in endpoints if endpoint["ServiceName"] == "com.amazonaws.ap-southeast-2.secretsmanager"]
    tls, = [entry for entry in secrets["PolicyDocument"]["Statement"]
            if entry["Resource"] == ref("ChatInferenceTlsBundleArn")]
    assert tls["Action"] == "secretsmanager:GetSecretValue"
    scope = tls["Condition"]["StringEquals"]
    assert scope["secretsmanager:VersionId"] == ref("ChatInferenceTlsVersionId")
    assert scope["aws:PrincipalArn"].endswith(":role/foodtech-customer-chat-inference-execution-dev")


if __name__ == "__main__":
    foundation_path, runtime_path, *mode = sys.argv[1:]
    assert mode in ([], ["false"], ["true"])
    test_inference(json.loads(Path(foundation_path).read_text()), json.loads(Path(runtime_path).read_text()),
                   preload=mode == ["true"])
