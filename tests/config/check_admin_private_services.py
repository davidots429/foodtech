"""Verify stopped private administrator services bind exact reviewed task revisions."""

import json
from pathlib import Path
import re
import sys


def verify(template, tasks, foundation, account):
    region = "ap-southeast-2"
    resources = {key: item for key, item in template["Resources"].items() if item["Type"] != "AWS::CDK::Metadata"}
    assert set(resources) == {"AdminApiService", "AdminWebService", "AdminApiRecords", "AdminWebRecords"}
    params = template["Parameters"]
    tags = [{"Key": "Environment", "Value": "dev"}, {"Key": "Project", "Value": "foodtech"}]
    task_families = {
        name: tasks["Resources"][tasks["Outputs"][name]["Value"]["Ref"]]["Properties"]["Family"]
        for name in ("AdminApiTaskArn", "AdminWebTaskArn")
    }
    prefix = f"arn:aws:ecs:{region}:{account}:task-definition/"
    for kind, label, subnet, group in (
        ("Api", "admin-api", "BusinessSubnetId", "AdminApiSecurityGroupId"),
        ("Web", "admin-web", "IntakeSubnetId", "AdminWebSecurityGroupId"),
    ):
        task_arn = f"Admin{kind}TaskArn"
        count = f"Admin{kind}DesiredCount"
        assert params[count]["Type"] == "Number"
        assert params[count]["Default"] == 0 and params[count]["AllowedValues"] == ["0", "1"]
        assert "Default" not in params[task_arn]
        pattern = params[task_arn]["AllowedPattern"]
        task = prefix + task_families[task_arn]
        assert re.fullmatch(pattern, task + ":4")
        for unsupported in (task, task + ":0", task + ":latest", task.replace(account, "000000000000") + ":1",
                            prefix + "foodtech-claim-business-api-dev:1"):
            assert not re.fullmatch(pattern, unsupported)
        service_id, registry_id = f"Admin{kind}Service", f"Admin{kind}Records"
        service, registry = resources[service_id], resources[registry_id]
        assert service["Type"] == "AWS::ECS::Service"
        assert registry["Type"] == "AWS::ServiceDiscovery::Service"
        assert registry["Properties"] == {
            "Name": label, "NamespaceId": {"Ref": "ClaimNamespaceId"},
            "DnsConfig": {"RoutingPolicy": "MULTIVALUE", "DnsRecords": [{"TTL": 10, "Type": "A"}]},
            "HealthCheckCustomConfig": {"FailureThreshold": 1}, "Tags": tags,
        }
        assert service["Properties"] == {
            "ServiceName": task_families[task_arn], "Cluster": {"Ref": "ClusterArn"},
            "TaskDefinition": {"Ref": task_arn}, "DesiredCount": {"Ref": count},
            "LaunchType": "FARGATE", "PlatformVersion": "1.4.0", "EnableExecuteCommand": False,
            "DeploymentController": {"Type": "ECS"},
            "DeploymentConfiguration": {
                "MinimumHealthyPercent": 0, "MaximumPercent": 100,
                "DeploymentCircuitBreaker": {"Enable": True, "Rollback": True},
            },
            "NetworkConfiguration": {"AwsvpcConfiguration": {
                "AssignPublicIp": "DISABLED", "Subnets": [{"Ref": subnet}], "SecurityGroups": [{"Ref": group}],
            }},
            "ServiceRegistries": [{"RegistryArn": {"Fn::GetAtt": [registry_id, "Arn"]}}], "Tags": tags,
        }
        assert template["Outputs"][f"Admin{kind}ServiceArn"]["Value"] == {"Ref": service_id}
        assert params[subnet]["Type"] == "AWS::EC2::Subnet::Id"
        assert params[group]["Type"] == "AWS::EC2::SecurityGroup::Id"
    assert resources["AdminWebService"]["DependsOn"] == ["AdminApiService"]
    assert template["Outputs"]["AdminApiUpstream"]["Value"] == tasks["Parameters"]["AdminApiUpstream"]["AllowedValues"][0]
    assert template["Outputs"]["AdminWebProbeOrigin"]["Value"] == "http://admin-web.ai-claim.foodtech.internal:8080"
    assert not re.fullmatch(params["ClaimNamespaceId"]["AllowedPattern"], "public.example.test")
    assert re.fullmatch(params["ClusterArn"]["AllowedPattern"],
                        f"arn:aws:ecs:{region}:{account}:cluster/foodtech-ai-claim-private-dev")
    outputs = ("BusinessSubnetId", "IntakeSubnetId", "AdminApiSecurityGroupId", "AdminWebSecurityGroupId",
               "VpcId", "ClusterArn")
    for name in (*outputs, "ClaimNamespaceId"):
        assert "Default" not in params[name]
    assert all(name in foundation["Outputs"] for name in outputs)
    verify_foundation(foundation)
    assert [rule["Assert"] for rule in template["Rules"]["AdminServiceInputs"]["Assertions"]] == [
        {"Fn::EachMemberIn": [{"Fn::ValueOfAll": ["AWS::EC2::Subnet::Id", "VpcId"]}, [{"Ref": "VpcId"}]]},
        {"Fn::Not": [{"Fn::Equals": [{"Ref": "BusinessSubnetId"}, {"Ref": "IntakeSubnetId"}]}]},
        {"Fn::Not": [{"Fn::Equals": [{"Ref": "AdminApiSecurityGroupId"}, {"Ref": "AdminWebSecurityGroupId"}]}]},
        {"Fn::Or": [{"Fn::Equals": [{"Ref": "AdminWebDesiredCount"}, "0"]},
                    {"Fn::Equals": [{"Ref": "AdminApiDesiredCount"}, "1"]}]},
    ]


def verify_foundation(foundation):
    resources = foundation["Resources"]
    output = {name: value["Value"] for name, value in foundation["Outputs"].items()}
    api_subnet, web_subnet = output["BusinessSubnetId"], output["IntakeSubnetId"]
    assert api_subnet != web_subnet
    for subnet in (api_subnet, web_subnet):
        resource = resources[subnet["Ref"]]
        assert resource["Type"] == "AWS::EC2::Subnet"
        assert resource["Properties"]["VpcId"] == output["VpcId"]
        assert resource["Properties"]["MapPublicIpOnLaunch"] is False
    for name in ("AdminApiSecurityGroupId", "AdminWebSecurityGroupId"):
        resource = resources[output[name]["Fn::GetAtt"][0]]
        assert resource["Type"] == "AWS::EC2::SecurityGroup"
        assert resource["Properties"]["VpcId"] == output["VpcId"]
    assert output["AdminApiSecurityGroupId"] != output["AdminWebSecurityGroupId"]
    cluster = resources[output["ClusterArn"]["Fn::GetAtt"][0]]
    assert cluster["Properties"]["ClusterName"] == "foodtech-ai-claim-private-dev"

    def route_table(subnet):
        association, = [row["Properties"] for row in resources.values()
                        if row["Type"] == "AWS::EC2::SubnetRouteTableAssociation"
                        and row["Properties"]["SubnetId"] == subnet]
        return association["RouteTableId"]

    api_route, web_route = route_table(api_subnet), route_table(web_subnet)
    internet_routes = [row["Properties"] for row in resources.values() if row["Type"] == "AWS::EC2::Route"
                       and row["Properties"].get("DestinationCidrBlock") == "0.0.0.0/0"]
    assert any(route["RouteTableId"] == api_route and "NatGatewayId" in route for route in internet_routes)
    assert not any(route["RouteTableId"] == web_route for route in internet_routes)
    gateways = [row["Properties"] for row in resources.values() if row["Type"] == "AWS::EC2::VPCEndpoint"
                and row["Properties"]["VpcEndpointType"] == "Gateway"]
    assert {gateway["ServiceName"]["Fn::Join"][1][-1] for gateway in gateways} == {".s3", ".dynamodb"}
    assert all(api_route in gateway["RouteTableIds"] and web_route in gateway["RouteTableIds"] for gateway in gateways)


if __name__ == "__main__":
    service, tasks, foundation, account = sys.argv[1:]
    verify(*(json.loads(Path(name).read_text()) for name in (service, tasks, foundation)), account)
