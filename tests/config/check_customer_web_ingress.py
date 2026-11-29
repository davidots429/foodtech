"""Verify the customer HTTPS listener, target, and optional edge subnets."""

import ipaddress
import json
from pathlib import Path
import re
import sys


def verify_ingress(template, account):
    resources = template["Resources"]
    assert sorted(r["Type"] for r in resources.values() if r["Type"] != "AWS::CDK::Metadata") == [
        "AWS::EC2::SecurityGroup", "AWS::ElasticLoadBalancingV2::Listener",
        "AWS::ElasticLoadBalancingV2::ListenerRule", "AWS::ElasticLoadBalancingV2::LoadBalancer",
        "AWS::ElasticLoadBalancingV2::TargetGroup",
    ]
    group = resources["CustomerIngressGroup"]["Properties"]
    assert group["SecurityGroupIngress"] == [
        {"CidrIp": {"Ref": "CustomerClientCidr"}, "IpProtocol": "tcp", "FromPort": 443, "ToPort": 443,
         "Description": "Reviewed clients to the HTTPS listener"},
    ]
    assert group["SecurityGroupEgress"] == [
        {"CidrIp": "255.255.255.255/32", "IpProtocol": "icmp", "FromPort": 252, "ToPort": 86,
         "Description": "Suppress the default wildcard egress"},
    ]
    alb = resources["CustomerLoadBalancer"]["Properties"]
    assert alb["Scheme"] == "internet-facing" and alb["Type"] == "application" and alb["IpAddressType"] == "ipv4"
    assert alb["Subnets"] == [{"Ref": "CustomerEdgePrimarySubnetId"}, {"Ref": "CustomerEdgeSecondarySubnetId"}]
    assert alb["SecurityGroups"] == [{"Fn::GetAtt": ["CustomerIngressGroup", "GroupId"]}]
    assert {a["Key"]: a["Value"] for a in alb["LoadBalancerAttributes"]} == {
        "idle_timeout.timeout_seconds": "120",
        "routing.http.drop_invalid_header_fields.enabled": "true",
        "routing.http.desync_mitigation_mode": "strictest",
    }
    target = resources["CustomerProxyTargetGroup"]["Properties"]
    assert target["TargetType"] == "ip" and target["Protocol"] == "HTTP" and target["Port"] == 8080
    assert target["HealthCheckPath"] == "/healthz" and target["Matcher"] == {"HttpCode": "204"}
    assert target["TargetGroupAttributes"] == [{"Key": "deregistration_delay.timeout_seconds", "Value": "120"}]
    assert "Targets" not in target
    listener = resources["CustomerHttpsListener"]["Properties"]
    assert listener["Protocol"] == "HTTPS" and listener["Port"] == 443
    assert listener["SslPolicy"] == "ELBSecurityPolicy-TLS13-1-2-2021-06"
    assert listener["Certificates"] == [{"CertificateArn": {"Ref": "CustomerCertificateArn"}}]
    assert listener["DefaultActions"] == [{"Type": "fixed-response", "FixedResponseConfig": {
        "StatusCode": "404", "ContentType": "text/plain", "MessageBody": "Not Found",
    }}]
    rule = resources["CustomerHostnameRule"]["Properties"]
    assert rule["ListenerArn"] == {"Ref": "CustomerHttpsListener"}
    assert rule["Conditions"] == [{"Field": "host-header", "HostHeaderConfig": {"Values": [{"Ref": "CustomerHostname"}]}}]
    assert rule["Actions"] == [{"Type": "forward", "TargetGroupArn": {"Ref": "CustomerProxyTargetGroup"}}]
    parameters = template["Parameters"]
    assert parameters["CustomerHostname"]["MaxLength"] == 128
    cert = f"arn:aws:acm:ap-southeast-2:{account}:certificate/00000000-0000-4000-8000-000000000001"
    for name, valid, invalid in (
        ("CustomerCertificateArn", cert, cert.replace("ap-southeast-2", "us-east-1")),
        ("CustomerHostname", "customer.example.test", "*.example.test"),
        ("CustomerClientCidr", "192.0.2.4/32", "300.0.0.0/33"),
    ):
        assert "Default" not in parameters[name]
        pattern = parameters[name]["AllowedPattern"]
        assert re.fullmatch(pattern, valid) and not re.fullmatch(pattern, invalid)
    assert template["Outputs"]["CustomerIngressTargetGroupArn"]["Value"] == {"Ref": "CustomerProxyTargetGroup"}


def verify_subnets(template, baseline):
    resources = template["Resources"]
    old = baseline["Resources"]
    assert all(resources[logical_id] == resource for logical_id, resource in old.items()
               if logical_id != "CDKMetadata")
    gateway, = [name for name, r in resources.items() if r["Type"] == "AWS::EC2::InternetGateway"]
    attachment, = [name for name, r in resources.items() if r["Type"] == "AWS::EC2::VPCGatewayAttachment"]
    assert all(r["Type"] != "AWS::EC2::EIP" for name, r in resources.items() if name not in old)
    cidrs = [ipaddress.ip_network(r["Properties"]["CidrBlock"])
             for r in old.values() if r["Type"] == "AWS::EC2::Subnet"]
    vpc_cidr, = [ipaddress.ip_network(r["Properties"]["CidrBlock"])
                 for r in old.values() if r["Type"] == "AWS::EC2::VPC"]
    for label, zone, cidr in (
        ("Primary", "AvailabilityZone", "10.45.0.128/27"),
        ("Secondary", "CustomerEdgeSecondaryAvailabilityZone", "10.45.0.160/27"),
    ):
        prefix = f"CustomerEdge{label}"
        subnet = resources[f"{prefix}Subnet"]["Properties"]
        assert subnet["AvailabilityZone"] == {"Ref": zone} and subnet["MapPublicIpOnLaunch"] is False
        assert subnet["CidrBlock"] == cidr
        subnet_cidr = ipaddress.ip_network(cidr)
        assert subnet_cidr.subnet_of(vpc_cidr)
        assert all(not subnet_cidr.overlaps(other) for other in cidrs)
        cidrs.append(subnet_cidr)
        table = resources[f"{prefix}RouteAssociation"]["Properties"]
        assert table == {"SubnetId": {"Ref": f"{prefix}Subnet"}, "RouteTableId": {"Ref": f"{prefix}Routes"}}
        route = resources[f"{prefix}InternetRoute"]
        assert route["Properties"] == {"GatewayId": {"Ref": gateway}, "DestinationCidrBlock": "0.0.0.0/0",
                                       "RouteTableId": {"Ref": f"{prefix}Routes"}}
        assert attachment in route["DependsOn"]
    zone_assert, = template["Rules"]["CustomerIngressSubnetsUseDifferentZones"]["Assertions"]
    assert zone_assert["Assert"] == {"Fn::Not": [{"Fn::Equals": [
        {"Ref": "AvailabilityZone"}, {"Ref": "CustomerEdgeSecondaryAvailabilityZone"},
    ]}]}


def load(path):
    return json.loads(Path(path).read_text())


if __name__ == "__main__":
    ingress, edge, isolated, account = sys.argv[1:]
    verify_ingress(load(ingress), account)
    verify_subnets(load(edge), load(isolated))
