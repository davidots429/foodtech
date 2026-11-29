"""Check the private-only ECS launch and DNS contract for AI claim intake."""
import json
import re
import sys
from pathlib import Path


def verify(template, account):
    resources = template["Resources"]
    expected = {
        "AWS::EC2::SecurityGroup", "AWS::EC2::SecurityGroupIngress", "AWS::EC2::SecurityGroupEgress",
        "AWS::ECS::Service", "AWS::ServiceDiscovery::PrivateDnsNamespace", "AWS::ServiceDiscovery::Service",
    }
    assert {r["Type"] for r in resources.values()} - {"AWS::CDK::Metadata"} == expected
    group = {"Fn::GetAtt": ["IntakeSecurityGroup", "GroupId"]}
    params = template["Parameters"]
    assert params["DesiredCount"]["Default"] == 0 and params["DesiredCount"]["AllowedValues"] == ["0", "1"]
    task_pattern = params["IntakeTaskDefinitionArn"]["AllowedPattern"]
    task = f"arn:aws:ecs:ap-southeast-2:{account}:task-definition/foodtech-ai-claim-intake-dev"
    assert re.fullmatch(task_pattern, task + ":7") and not re.fullmatch(task_pattern, task)
    assert not re.fullmatch(task_pattern, task.replace("claim-intake", "claim-worker") + ":7")
    assertions = template["Rules"]["PrivateNetworkParameters"]["Assertions"]
    assert assertions[0]["Assert"] == {"Fn::EachMemberIn": [
        {"Fn::ValueOfAll": ["AWS::EC2::Subnet::Id", "VpcId"]}, {"Fn::RefAll": "AWS::EC2::VPC::Id"},
    ]}
    group_rules = resources["IntakeSecurityGroup"]["Properties"]
    ingress, = group_rules["SecurityGroupIngress"]
    assert (ingress["FromPort"], ingress["ToPort"], ingress["SourceSecurityGroupId"]) == (
        8443, 8443, {"Ref": "BusinessApiSecurityGroupId"})
    rules = group_rules["SecurityGroupEgress"]
    assert len(rules) == 3
    assert all("CidrIp" not in r and "CidrIpv6" not in r and r["IpProtocol"] == "tcp"
               and r["FromPort"] == r["ToPort"] == 443 for r in rules)
    assert [r["DestinationPrefixListId"] for r in rules if "DestinationPrefixListId" in r] == [
        {"Ref": "S3PrefixListId"}, {"Ref": "DynamoDbPrefixListId"}]
    assert rules[0]["DestinationSecurityGroupId"] == {"Ref": "EndpointSecurityGroupId"}
    client_route = resources["BusinessToIntake"]["Properties"]
    access_route = resources["IntakeToEndpoints"]["Properties"]
    assert client_route["GroupId"] == {"Ref": "BusinessApiSecurityGroupId"}
    assert (client_route["DestinationSecurityGroupId"], client_route["ToPort"]) == (group, 8443)
    assert access_route["GroupId"] == {"Ref": "EndpointSecurityGroupId"}
    assert (access_route["SourceSecurityGroupId"], access_route["ToPort"]) == (group, 443)
    service = resources["IntakeService"]["Properties"]
    assert service["LaunchType"] == "FARGATE" and service["EnableExecuteCommand"] is False
    assert service["DesiredCount"] == {"Ref": "DesiredCount"} and service["TaskDefinition"] == {"Ref": "IntakeTaskDefinitionArn"}
    assert service["NetworkConfiguration"]["AwsvpcConfiguration"] == {
        "AssignPublicIp": "DISABLED", "SecurityGroups": [group], "Subnets": [{"Ref": "IntakeSubnetId"}],
    }
    assert service["ServiceRegistries"] == [{"RegistryArn": {"Fn::GetAtt": ["IntakeRecords", "Arn"]}}]
    namespace = resources["Namespace"]["Properties"]
    assert namespace["Name"] == "ai-claim.foodtech.internal" and namespace["Vpc"] == {"Ref": "VpcId"}
    assert resources["IntakeRecords"]["Properties"]["DnsConfig"] == {
        "RoutingPolicy": "MULTIVALUE", "DnsRecords": [{"TTL": 10, "Type": "A"}],
    }
    assert template["Outputs"]["ClaimNamespaceId"]["Value"] == {"Fn::GetAtt": ["Namespace", "Id"]}
    assert template["Outputs"]["IntakeOrigin"]["Value"] == "https://intake.ai-claim.foodtech.internal:8443"


if __name__ == "__main__":
    verify(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
