"""Verify the opt-in external AI Worker subnet and its exact egress boundary."""

import ipaddress
import json
from pathlib import Path
import sys


def verify(template, reuse_nat):
    resources = template["Resources"]

    def select(type_name):
        return {name: value for name, value in resources.items() if value["Type"] == type_name}

    subnet = resources["ClaimWorkerSubnet"]["Properties"]
    assert subnet["AvailabilityZone"] == {"Ref": "AvailabilityZone"}
    assert subnet["CidrBlock"] == "10.45.0.192/27" and subnet["MapPublicIpOnLaunch"] is False
    ranges = [ipaddress.ip_network(source["Properties"]["CidrBlock"])
              for source in select("AWS::EC2::Subnet").values()]
    assert all(not first.overlaps(second) for index, first in enumerate(ranges) for second in ranges[index + 1:])
    nat, = select("AWS::EC2::NatGateway")
    address, = select("AWS::EC2::EIP")
    gateway, = select("AWS::EC2::InternetGateway")
    attachment, = select("AWS::EC2::VPCGatewayAttachment")
    assert template["Outputs"]["ClaimWorkerSubnetId"]["Value"] == {"Ref": "ClaimWorkerSubnet"}
    assert resources["ClaimWorkerRouteAssociation"]["Properties"] == {
        "RouteTableId": {"Ref": "ClaimWorkerRoutes"}, "SubnetId": {"Ref": "ClaimWorkerSubnet"},
    }
    assert resources["ClaimWorkerNatRoute"]["Properties"] == {
        "DestinationCidrBlock": "0.0.0.0/0", "RouteTableId": {"Ref": "ClaimWorkerRoutes"}, "NatGatewayId": {"Ref": nat},
    }
    worker_default_routes = [r["Properties"] for r in select("AWS::EC2::Route").values()
                             if r["Properties"]["RouteTableId"] == {"Ref": "ClaimWorkerRoutes"}]
    assert len(worker_default_routes) == 1 and "GatewayId" not in worker_default_routes[0]

    if reuse_nat:
        assert nat != "ClaimWorkerNat" and "ClaimWorkerNatSubnet" not in resources
        assert "BusinessSubnetId" in template["Outputs"]
    else:
        assert nat == "ClaimWorkerNat" and "BusinessSubnetId" not in template["Outputs"]
        nat_props = resources["ClaimWorkerNat"]["Properties"]
        assert {key: value for key, value in nat_props.items() if key != "Tags"} == {
            "AllocationId": {"Fn::GetAtt": [address, "AllocationId"]},
            "ConnectivityType": "public", "SubnetId": {"Ref": "ClaimWorkerNatSubnet"},
        }
        assert resources["ClaimWorkerNatSubnet"]["Properties"]["CidrBlock"] == "10.45.0.224/27"
        assert set(resources["ClaimWorkerNat"]["DependsOn"]) == {
            "ClaimWorkerNatInternetRoute", "ClaimWorkerNatRouteAssociation",
        }
        assert resources["ClaimWorkerNatInternetRoute"]["Properties"]["GatewayId"] == {"Ref": gateway}
        assert attachment in resources["ClaimWorkerNatInternetRoute"]["DependsOn"]

    verify_security_group(template, public_https=True)
    for endpoint in select("AWS::EC2::VPCEndpoint").values():
        props = endpoint["Properties"]
        if props["VpcEndpointType"] == "Gateway":
            assert {"Ref": "ClaimWorkerRoutes"} in props["RouteTableIds"]
        else:
            assert {"Ref": "ClaimWorkerSubnet"} not in props["SubnetIds"]
    assert not select("AWS::ECS::Service") and not select("AWS::ECS::TaskDefinition") and not select("AWS::IAM::Role")


def verify_security_group(template, *, public_https):
    resources = template["Resources"]
    group = template["Outputs"]["ClaimWorkerSecurityGroupId"]["Value"]
    endpoints = template["Outputs"]["EndpointSecurityGroupId"]["Value"]
    inline = resources[group["Fn::GetAtt"][0]]["Properties"]
    assert "SecurityGroupIngress" not in inline
    assert inline["SecurityGroupEgress"] == [{
        "IpProtocol": "icmp", "FromPort": 252, "ToPort": 86, "CidrIp": "255.255.255.255/32",
        "Description": "Suppress default wildcard egress",
    }]
    standalone = [r["Properties"] for r in resources.values()
                  if r["Type"] == "AWS::EC2::SecurityGroupEgress" and r["Properties"]["GroupId"] == group]
    assert len(standalone) == (4 if public_https else 3)
    assert all(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 443 for rule in standalone)
    assert [rule["CidrIp"] for rule in standalone if "CidrIp" in rule] == (["0.0.0.0/0"] if public_https else [])
    assert not any("CidrIpv6" in rule for rule in standalone)
    assert [rule["DestinationSecurityGroupId"] for rule in standalone if "DestinationSecurityGroupId" in rule] == [endpoints]
    assert {rule["DestinationPrefixListId"]["Ref"] for rule in standalone if "DestinationPrefixListId" in rule} == {
        "S3PrefixListId", "DynamoDbPrefixListId",
    }
    accepted, = [r["Properties"] for r in resources.values() if r["Type"] == "AWS::EC2::SecurityGroupIngress"
                 and r["Properties"].get("SourceSecurityGroupId") == group]
    assert accepted["GroupId"] == endpoints and accepted["FromPort"] == accepted["ToPort"] == 443


def verify_aws_only(template, *, cognito_access):
    verify_security_group(template, public_https=False)
    outputs = template["Outputs"]
    subnet = outputs["ClaimWorkerSubnetId"]["Value"]
    assert subnet == outputs["IntakeSubnetId"]["Value"]
    values = list(template["Resources"].values())
    route_table, = [r["Properties"]["RouteTableId"] for r in values
                    if r["Type"] == "AWS::EC2::SubnetRouteTableAssociation" and r["Properties"]["SubnetId"] == subnet]
    assert not any(r["Type"] == "AWS::EC2::Route" and r["Properties"]["RouteTableId"] == route_table for r in values)
    assert not template["Resources"][subnet["Ref"]]["Properties"].get("MapPublicIpOnLaunch", False)
    gateway_endpoints = [r["Properties"] for r in values
                         if r["Type"] == "AWS::EC2::VPCEndpoint" and r["Properties"]["VpcEndpointType"] == "Gateway"]
    assert len(gateway_endpoints) == 2 and all(route_table in r["RouteTableIds"] for r in gateway_endpoints)
    assert sum(r["Type"] == "AWS::EC2::NatGateway" for r in values) == int(cognito_access)
    assert sum(r["Type"] == "AWS::EC2::EIP" for r in values) == int(cognito_access)
    assert sum(r["Type"] == "AWS::EC2::InternetGateway" for r in values) == int(cognito_access)
    assert all(r["Type"] not in {"AWS::ECS::Service", "AWS::ECS::TaskDefinition", "AWS::IAM::Role"} for r in values)


if __name__ == "__main__":
    assert len(sys.argv) in (3, 5)
    isolated, cognito = [json.loads(Path(path).read_text()) for path in sys.argv[1:3]]
    verify(isolated, reuse_nat=False)
    verify(cognito, reuse_nat=True)
    if len(sys.argv) == 5:
        aws_only_isolated, aws_only_cognito = [json.loads(Path(path).read_text()) for path in sys.argv[3:]]
        verify_aws_only(aws_only_isolated, cognito_access=False)
        verify_aws_only(aws_only_cognito, cognito_access=True)
