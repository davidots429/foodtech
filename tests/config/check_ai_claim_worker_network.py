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

    group = template["Outputs"]["ClaimWorkerSecurityGroupId"]["Value"]
    endpoints = template["Outputs"]["EndpointSecurityGroupId"]["Value"]
    inline = resources[group["Fn::GetAtt"][0]]["Properties"]
    assert "SecurityGroupIngress" not in inline
    standalone = [r["Properties"] for r in select("AWS::EC2::SecurityGroupEgress").values()
                  if r["Properties"]["GroupId"] == group]
    assert len(standalone) == 4
    assert all(rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 443 for rule in standalone)
    assert [rule["CidrIp"] for rule in standalone if "CidrIp" in rule] == ["0.0.0.0/0"]
    assert [rule["DestinationSecurityGroupId"] for rule in standalone if "DestinationSecurityGroupId" in rule] == [endpoints]
    assert {rule["DestinationPrefixListId"]["Ref"] for rule in standalone if "DestinationPrefixListId" in rule} == {
        "S3PrefixListId", "DynamoDbPrefixListId",
    }
    accepted, = [r["Properties"] for r in select("AWS::EC2::SecurityGroupIngress").values()
                 if r["Properties"].get("SourceSecurityGroupId") == group]
    assert accepted["GroupId"] == endpoints and accepted["FromPort"] == accepted["ToPort"] == 443
    for endpoint in select("AWS::EC2::VPCEndpoint").values():
        props = endpoint["Properties"]
        if props["VpcEndpointType"] == "Gateway":
            assert {"Ref": "ClaimWorkerRoutes"} in props["RouteTableIds"]
        else:
            assert {"Ref": "ClaimWorkerSubnet"} not in props["SubnetIds"]
    assert not select("AWS::ECS::Service") and not select("AWS::ECS::TaskDefinition") and not select("AWS::IAM::Role")


if __name__ == "__main__":
    isolated, cognito = [json.loads(Path(path).read_text()) for path in sys.argv[1:]]
    verify(isolated, reuse_nat=False)
    verify(cognito, reuse_nat=True)
