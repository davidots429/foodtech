"""Verify the developer-only customer proxy and Cognito networking definitions."""

import json
from pathlib import Path
import re
import sys


def verify_service(template, account):
    resources = template["Resources"]
    assert sorted(resource["Type"] for resource in resources.values() if resource["Type"] != "AWS::CDK::Metadata") == [
        "AWS::EC2::SecurityGroupEgress", "AWS::EC2::SecurityGroupIngress", "AWS::ECS::Service",
        "AWS::ServiceDiscovery::Service",
    ]
    region = "ap-southeast-2"
    arn = f"arn:aws:ecs:{region}:{account}"
    parameters = template["Parameters"]
    for name, accepted, rejected in (
        ("BusinessTaskDefinitionArn", f"{arn}:task-definition/foodtech-claim-business-api-dev:3",
         f"{arn}:task-definition/foodtech-claim-business-api-dev"),
        ("ClusterArn", f"{arn}:cluster/foodtech-ai-claim-private-dev", f"{arn}:cluster/foodtech-other-dev"),
        ("ClaimNamespaceId", "ns-abcdef12345678", "public.example.test"),
    ):
        assert "Default" not in parameters[name]
        pattern = parameters[name]["AllowedPattern"]
        assert re.fullmatch(pattern, accepted) and not re.fullmatch(pattern, rejected)
    assert parameters["DesiredCount"]["Default"] == 0 and parameters["DesiredCount"]["AllowedValues"] == ["0", "1"]
    assertions = template["Rules"]["BusinessNetworkInputs"]["Assertions"]
    assert assertions[0]["Assert"] == {"Fn::EachMemberIn": [
        {"Fn::ValueOfAll": ["AWS::EC2::Subnet::Id", "VpcId"]}, [{"Ref": "VpcId"}],
    ]}
    assert assertions[1]["Assert"] == {"Fn::Not": [{"Fn::Equals": [
        {"Ref": "BusinessApiSecurityGroupId"}, {"Ref": "CustomerProxySecurityGroupId"},
    ]}]}
    business, proxy = {"Ref": "BusinessApiSecurityGroupId"}, {"Ref": "CustomerProxySecurityGroupId"}
    for logical_id, group, peer_field, peer in (
        ("CustomerProxyToBusiness", proxy, "DestinationSecurityGroupId", business),
        ("BusinessFromCustomerProxy", business, "SourceSecurityGroupId", proxy),
    ):
        rule = resources[logical_id]["Properties"]
        assert rule["GroupId"] == group and rule[peer_field] == peer
        assert rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 8080
        assert "CidrIp" not in rule and "CidrIpv6" not in rule
    record = resources["BusinessRecords"]["Properties"]
    assert record["Name"] == "business" and record["NamespaceId"] == {"Ref": "ClaimNamespaceId"}
    assert record["DnsConfig"] == {"RoutingPolicy": "MULTIVALUE", "DnsRecords": [{"TTL": 10, "Type": "A"}]}
    service = resources["BusinessService"]
    assert set(service["DependsOn"]) == {"CustomerProxyToBusiness", "BusinessFromCustomerProxy"}
    assert service["Properties"]["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED", "SecurityGroups": [business], "Subnets": [{"Ref": "BusinessSubnetId"}],
    }
    assert service["Properties"]["LaunchType"] == "FARGATE"
    assert service["Properties"]["DesiredCount"] == {"Ref": "DesiredCount"}
    assert service["Properties"]["EnableExecuteCommand"] is False
    assert service["Properties"]["TaskDefinition"] == {"Ref": "BusinessTaskDefinitionArn"}
    assert service["Properties"]["ServiceRegistries"] == [{"RegistryArn": {"Fn::GetAtt": ["BusinessRecords", "Arn"]}}]
    assert template["Outputs"]["CustomerClaimApiUpstream"]["Value"] == "business.ai-claim.foodtech.internal:8080"


def verify_cognito(template):
    resources = template["Resources"]

    def get(resource_type):
        return {key: value["Properties"] for key, value in resources.items() if value["Type"] == resource_type}

    outputs = template["Outputs"]
    business_subnet = outputs["BusinessSubnetId"]["Value"]["Ref"]
    isolated_subnet = outputs["IntakeSubnetId"]["Value"]["Ref"]
    assert business_subnet != isolated_subnet
    subnets = get("AWS::EC2::Subnet")
    assert len(subnets) == 3 and all(not subnet.get("MapPublicIpOnLaunch", False) for subnet in subnets.values())
    eip, = get("AWS::EC2::EIP")
    nat, = get("AWS::EC2::NatGateway")
    igw, = get("AWS::EC2::InternetGateway")
    nat_config = get("AWS::EC2::NatGateway")[nat]
    assert nat_config["AllocationId"] == {"Fn::GetAtt": [eip, "AllocationId"]}
    public_subnet = nat_config["SubnetId"]["Ref"]
    assert {business_subnet, isolated_subnet, public_subnet} == set(subnets)
    tables = {item["SubnetId"]["Ref"]: item["RouteTableId"]
              for item in get("AWS::EC2::SubnetRouteTableAssociation").values()}
    routes = get("AWS::EC2::Route").values()
    assert len(routes) == 2 and all(route["DestinationCidrBlock"] == "0.0.0.0/0" for route in routes)
    assert {k: v for route in routes for k, v in route.items() if k in {"NatGatewayId", "GatewayId"}} == {
        "NatGatewayId": {"Ref": nat}, "GatewayId": {"Ref": igw},
    }
    assert next(route["RouteTableId"] for route in routes if "NatGatewayId" in route) == tables[business_subnet]
    assert next(route["RouteTableId"] for route in routes if "GatewayId" in route) == tables[public_subnet]
    assert all(route["RouteTableId"] != tables[isolated_subnet] for route in routes)
    for endpoint in get("AWS::EC2::VPCEndpoint").values():
        if endpoint["VpcEndpointType"] == "Gateway":
            assert len(endpoint["RouteTableIds"]) == 2
            assert all(tables[key] in endpoint["RouteTableIds"] for key in (business_subnet, isolated_subnet))
        else:
            assert endpoint["SubnetIds"] == [{"Ref": isolated_subnet}]
    public_rule, = [item for item in get("AWS::EC2::SecurityGroupEgress").values() if "CidrIp" in item]
    assert public_rule["GroupId"] == outputs["BusinessApiSecurityGroupId"]["Value"]
    assert public_rule["CidrIp"] == "0.0.0.0/0"
    assert public_rule["IpProtocol"] == "tcp" and public_rule["FromPort"] == public_rule["ToPort"] == 443
    assert not get("AWS::ECS::Service") and not get("AWS::ECS::TaskDefinition")


if __name__ == "__main__":
    verify_service(json.loads(Path(sys.argv[1]).read_text()), sys.argv[3])
    verify_cognito(json.loads(Path(sys.argv[2]).read_text()))
