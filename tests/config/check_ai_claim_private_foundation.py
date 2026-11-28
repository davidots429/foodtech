"""Verify the private network and exact AWS endpoint policies for Claim Check."""
import json
import re
import sys
from pathlib import Path


def values(value):
    return value if isinstance(value, list) else [value]


def verify(template, account):
    resources = list(template["Resources"].values())
    resource_types = {item["Type"] for item in resources}
    assert not resource_types.intersection({
        "AWS::EC2::InternetGateway", "AWS::EC2::NatGateway", "AWS::EC2::EIP", "AWS::EC2::Route",
        "AWS::ECS::TaskDefinition", "AWS::ECS::Service", "AWS::Route53::HostedZone",
    })
    vpc, = [item["Properties"] for item in resources if item["Type"] == "AWS::EC2::VPC"]
    assert vpc["EnableDnsSupport"] and vpc["EnableDnsHostnames"]
    subnet, = [item["Properties"] for item in resources if item["Type"] == "AWS::EC2::Subnet"]
    assert not subnet.get("MapPublicIpOnLaunch", False)
    security_groups = [item["Properties"] for item in resources if item["Type"] == "AWS::EC2::SecurityGroup"]
    assert len(security_groups) == 3
    for group in security_groups:
        sentinel, = group["SecurityGroupEgress"]
        assert (sentinel["IpProtocol"], sentinel["FromPort"], sentinel["ToPort"], sentinel["CidrIp"]) == (
            "icmp", 252, 86, "255.255.255.255/32")
    for item in resources:
        if item["Type"] != "AWS::EC2::SecurityGroupEgress":
            continue
        rule = item["Properties"]
        assert not {"CidrIp", "CidrIpv6"}.intersection(rule)
        assert rule["IpProtocol"] == "tcp" and rule["FromPort"] == rule["ToPort"] == 443

    region = "ap-southeast-2"
    endpoints = {}
    for item in resources:
        if item["Type"] != "AWS::EC2::VPCEndpoint":
            continue
        props = item["Properties"]
        name = props["ServiceName"]
        if isinstance(name, dict):
            delimiter, parts = name["Fn::Join"]
            assert delimiter == "" and parts[:2] == ["com.amazonaws.", {"Ref": "AWS::Region"}]
            name = parts[0] + region + parts[2]
        assert name.startswith(f"com.amazonaws.{region}.")
        endpoints[name.removeprefix(f"com.amazonaws.{region}.")] = props
    interfaces = {"ecr.api", "ecr.dkr", "logs", "secretsmanager", "kms", "sqs"}
    assert endpoints.keys() == interfaces | {"s3", "dynamodb"}
    assert all(endpoints[name]["VpcEndpointType"] == "Interface" and endpoints[name]["PrivateDnsEnabled"]
               and len(endpoints[name]["SecurityGroupIds"]) == 1 for name in interfaces)
    assert all(endpoints[name]["VpcEndpointType"] == "Gateway" and len(endpoints[name]["RouteTableIds"]) == 1
               for name in {"s3", "dynamodb"})
    for name, endpoint in endpoints.items():
        for statement in endpoint["PolicyDocument"]["Statement"]:
            if name != "s3":
                assert statement["Condition"] == {"StringEquals": {"aws:PrincipalAccount": account}}
            if "*" in values(statement["Resource"]):
                assert name == "ecr.api" and values(statement["Action"]) == ["ecr:GetAuthorizationToken"]

    qs, = endpoints["sqs"]["PolicyDocument"]["Statement"]
    assert set(values(qs["Action"])) == {"sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage"}
    assert qs["Resource"] == f"arn:aws:sqs:{region}:{account}:foodtech-ai-claims-dev"
    kms = {statement["Resource"]["Ref"]: set(values(statement["Action"]))
           for statement in endpoints["kms"]["PolicyDocument"]["Statement"]}
    assert kms == {
        "ClaimPseudonymKeyArn": {"kms:GenerateMac"},
        "ClaimEnvelopeKeyArn": {"kms:GenerateDataKey", "kms:Decrypt"},
        "CredentialVaultKeyArn": {"kms:Decrypt"},
    }
    secret, = endpoints["secretsmanager"]["PolicyDocument"]["Statement"]
    assert secret["Resource"] == [{"Ref": "IntakeTlsMaterialArn"}, {"Ref": "BusinessTlsMaterialArn"}]
    pattern = template["Parameters"]["IntakeTlsMaterialArn"]["AllowedPattern"]
    secret_name = f"arn:aws:secretsmanager:{region}:{account}:secret:foodtech/ai-claim-intake-dev/tls-A1b2c3"
    assert re.fullmatch(pattern, secret_name) and not re.fullmatch(pattern, secret_name + "-other")
    dynamo = endpoints["dynamodb"]["PolicyDocument"]["Statement"]
    assert not any("dynamodb:Scan" in values(statement["Action"]) for statement in dynamo)
    query, = [statement for statement in dynamo if "dynamodb:Query" in values(statement["Action"])]
    assert query["Resource"] == f"arn:aws:dynamodb:{region}:{account}:table/foodtech-ai-claims-dev/index/claim-expiry"
    s3, = endpoints["s3"]["PolicyDocument"]["Statement"]
    assert s3["Resource"] == f"arn:aws:s3:::prod-{region}-starport-layer-bucket/*"
    assert template["Outputs"].keys() >= {
        "VpcId", "IntakeSubnetId", "ClusterArn", "EndpointSecurityGroupId", "BusinessApiSecurityGroupId",
        "MaintenanceSecurityGroupId", "DynamoDbGatewayPrefixListId", "S3GatewayPrefixListId",
    }


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
