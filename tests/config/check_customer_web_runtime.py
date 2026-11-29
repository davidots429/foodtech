"""Check the customer proxy service and its optional VPC endpoint access."""

import json
from pathlib import Path
import re
import sys


def verify_runtime(template, account):
    resources = template["Resources"]
    assert sorted(r["Type"] for r in resources.values() if r["Type"] != "AWS::CDK::Metadata") == sorted([
        "AWS::ECS::TaskDefinition", "AWS::ECS::Service", "AWS::IAM::Role", "AWS::IAM::Policy",
        "AWS::Logs::LogGroup", "AWS::EC2::SecurityGroupIngress", "AWS::EC2::SecurityGroupIngress",
        "AWS::EC2::SecurityGroupEgress", "AWS::EC2::SecurityGroupEgress",
    ])
    task = resources["ProxyTask"]["Properties"]
    service = resources["ProxyService"]["Properties"]
    assert "TaskRoleArn" not in task
    assert task["NetworkMode"] == "awsvpc" and task["RequiresCompatibilities"] == ["FARGATE"]
    assert task["Volumes"] == [{"Name": "proxy-tmp"}]
    container, = task["ContainerDefinitions"]
    assert container["Image"] == {"Ref": "CustomerWebImageUri"} and container["User"] == "101:101"
    assert container["ReadonlyRootFilesystem"] is True and container["Privileged"] is False
    assert container["LinuxParameters"] == {"Capabilities": {"Drop": ["ALL"]}}
    assert container["MountPoints"] == [{"ContainerPath": "/tmp", "ReadOnly": False, "SourceVolume": "proxy-tmp"}]
    assert container["PortMappings"] == [{"ContainerPort": 8080, "Protocol": "tcp"}]
    assert container["HealthCheck"]["Command"][-1] == "http://127.0.0.1:8080/healthz"
    assert {e["Name"]: e["Value"] for e in container["Environment"]} == {
        "FOODTECH_CUSTOMER_API_UPSTREAM": {"Fn::Join": [":", [
            {"Ref": "CustomerCoreApiHostname"}, {"Ref": "CustomerCoreApiPort"},
        ]]},
        "FOODTECH_CLAIM_API_UPSTREAM": "business.ai-claim.foodtech.internal:8080",
    }
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED", "SecurityGroups": [{"Ref": "CustomerProxySecurityGroupId"}],
        "Subnets": [{"Ref": "ProxySubnetId"}],
    }
    assert service["LoadBalancers"] == [{"ContainerName": "web", "ContainerPort": 8080,
                                         "TargetGroupArn": {"Ref": "CustomerIngressTargetGroupArn"}}]
    assert service["TaskDefinition"] == {"Ref": "ProxyTask"}
    assert template["Parameters"]["DesiredCount"]["Default"] == 0
    rules = template["Rules"]["CustomerWebNetworkInputs"]["Assertions"]
    assert len(rules) == 5
    assert rules[0]["Assert"] == {"Fn::EachMemberIn": [
        {"Fn::ValueOfAll": ["AWS::EC2::Subnet::Id", "VpcId"]}, [{"Ref": "VpcId"}],
    ]}
    assert rules[-1]["Assert"] == {"Fn::Not": [{"Fn::Equals": [
        {"Ref": "CustomerCoreApiHostname"}, "business.ai-claim.foodtech.internal",
    ]}]}
    pattern = template["Parameters"]["CustomerWebImageUri"]["AllowedPattern"]
    repo = f"{account}.dkr.ecr.ap-southeast-2.amazonaws.com/foodtech/customer-web-dev"
    assert re.fullmatch(pattern, repo + "@sha256:" + "a" * 64)
    assert not re.fullmatch(pattern, repo + ":latest")
    for prefix, source, dest, port in (
        ("IngressToProxy", "CustomerIngressSecurityGroupId", "CustomerProxySecurityGroupId", 8080),
        ("ProxyToCore", "CustomerProxySecurityGroupId", "CustomerCoreApiSecurityGroupId", {"Ref": "CustomerCoreApiPort"}),
    ):
        egress = resources[f"{prefix}Egress"]["Properties"]
        ingress = resources[f"{prefix}Ingress"]["Properties"]
        assert egress["GroupId"] == ingress["SourceSecurityGroupId"] == {"Ref": source}
        assert egress["DestinationSecurityGroupId"] == ingress["GroupId"] == {"Ref": dest}
        for rule in (egress, ingress):
            assert rule["IpProtocol"] == "tcp" and rule["ToPort"] == rule["FromPort"] == port
            assert "CidrIp" not in rule and "CidrIpv6" not in rule
    trust, = [r["Properties"]["AssumeRolePolicyDocument"]["Statement"][0]
              for r in resources.values() if r["Type"] == "AWS::IAM::Role"]
    assert trust["Principal"] == {"Service": "ecs-tasks.amazonaws.com"}
    assert trust["Condition"] == {"StringEquals": {"aws:SourceAccount": account},
                                 "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:ap-southeast-2:{account}:*"}}
    policies, = [r["Properties"]["PolicyDocument"]["Statement"]
                 for r in resources.values() if r["Type"] == "AWS::IAM::Policy"]
    assert [p["Action"] for p in policies] == [
        "ecr:GetAuthorizationToken", ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
        ["logs:CreateLogStream", "logs:PutLogEvents"],
    ]
    assert [p["Resource"] for p in policies] == [
        "*", f"arn:aws:ecr:ap-southeast-2:{account}:repository/foodtech/customer-web-dev",
        f"arn:aws:logs:ap-southeast-2:{account}:log-group:/foodtech/dev/customer-web:log-stream:app/web/*",
    ]
    assert all(p["Condition"] == {"StringEquals": {"aws:RequestedRegion": "ap-southeast-2"}} for p in policies)


def verify_foundation(template, baseline, account):
    resources = template["Resources"]
    base_resources = baseline["Resources"]
    dropped = base_resources.keys() - resources.keys()
    assert not dropped
    added = [r for key, r in resources.items() if key not in base_resources]
    assert sorted(r["Type"] for r in added) == [
        "AWS::EC2::SecurityGroup", "AWS::EC2::SecurityGroupEgress", "AWS::EC2::SecurityGroupEgress",
        "AWS::EC2::SecurityGroupIngress",
    ]
    source = template["Outputs"]["CustomerProxySecurityGroupId"]["Value"]
    egress = [r["Properties"] for r in added if r["Type"] == "AWS::EC2::SecurityGroupEgress"]
    assert all(r["GroupId"] == source and r["FromPort"] == r["ToPort"] == 443 for r in egress)
    egress_prefix, = [r["DestinationPrefixListId"] for r in egress if "DestinationPrefixListId" in r]
    assert egress_prefix == {"Ref": "S3PrefixListId"}
    endpoint = template["Outputs"]["EndpointSecurityGroupId"]["Value"]
    assert any(r.get("DestinationSecurityGroupId") == endpoint for r in egress)
    ingress, = [r["Properties"] for r in added if r["Type"] == "AWS::EC2::SecurityGroupIngress"]
    assert ingress["GroupId"] == endpoint and ingress["SourceSecurityGroupId"] == source
    changed = [(base_resources[key], resources[key]) for key in base_resources if base_resources[key] != resources[key]]
    assert len(changed) == 3
    expected_resources = set()
    for old, new in changed:
        props = new["Properties"]
        assert new["Type"] == "AWS::EC2::VPCEndpoint"
        target = props["PolicyDocument"]["Statement"][-1]["Resource"][-1]
        expected_resources.add(target)
        props["PolicyDocument"]["Statement"][-1]["Resource"].pop()
        assert new == old
    assert expected_resources == {
        f"arn:aws:ecr:ap-southeast-2:{account}:repository/foodtech/customer-web-dev",
        f"arn:aws:logs:ap-southeast-2:{account}:log-group:/foodtech/dev/customer-web:log-stream:app/web/*",
    }


def verify_task_only(template, service):
    resources = template["Resources"]
    assert sorted(resource["Type"] for resource in resources.values()
                  if resource["Type"] != "AWS::CDK::Metadata") == sorted([
        "AWS::ECS::TaskDefinition", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Logs::LogGroup",
    ])
    assert template["Metadata"]["AWSToolsMetrics"]["AWSAgentToolkit"] == "aws-cloudformation@3"
    assert service["Resources"].keys() - resources.keys() == {
        "ProxyService", "IngressToProxyIngress", "IngressToProxyEgress", "ProxyToCoreIngress", "ProxyToCoreEgress",
    }
    # Adding the service preserves the task, execution role/policy and log
    # exactly. CDK analytics metadata describes a different resource set.
    assert all(r == service["Resources"][key] for key, r in resources.items() if r["Type"] != "AWS::CDK::Metadata")
    assert set(template["Outputs"]) == {"CustomerWebTaskArn"}
    assert template["Outputs"]["CustomerWebTaskArn"] == service["Outputs"]["CustomerWebTaskArn"]
    assert template.get("Rules", {}) == {
        key: rule for key, rule in service.get("Rules", {}).items() if key == "CheckBootstrapVersion"
    }
    parameters = template["Parameters"]
    application_parameters = {"CustomerWebImageUri", "CustomerCoreApiHostname", "CustomerCoreApiPort"}
    assert set(parameters) - {"BootstrapVersion"} == application_parameters
    assert parameters.get("BootstrapVersion") == service["Parameters"].get("BootstrapVersion")
    assert all(spec["Type"] == service["Parameters"][name]["Type"] for name, spec in parameters.items())
    assert parameters["CustomerWebImageUri"] == service["Parameters"]["CustomerWebImageUri"]
    assert parameters["CustomerCoreApiHostname"]["AllowedPattern"] == r"^core[.]ai-claim[.]foodtech[.]internal$"
    assert parameters["CustomerCoreApiPort"]["MinValue"] == parameters["CustomerCoreApiPort"]["MaxValue"] == 8080
    assert service["Parameters"]["DesiredCount"]["Default"] == 0
    log, = (r for r in resources.values() if r["Type"] == "AWS::Logs::LogGroup")
    assert log["DeletionPolicy"] == log["UpdateReplacePolicy"] == "Retain"
    assert log["Properties"]["RetentionInDays"] == 7


if __name__ == "__main__":
    task, enabled, baseline, account, *task_only = sys.argv[1:]
    service_template = json.loads(Path(task).read_text())
    verify_runtime(service_template, account)
    verify_foundation(json.loads(Path(enabled).read_text()), json.loads(Path(baseline).read_text()), account)
    if task_only:
        path, = task_only
        verify_task_only(json.loads(Path(path).read_text()), service_template)
