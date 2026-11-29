import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";

const serviceName = "foodtech-claim-business-api-dev";
const dnsLabel = "business";
const port = 8080;
export const claimBusinessUpstream = `${dnsLabel}.${claimNamespaceName}:${port}`;

export class AiClaimBusinessNetworkStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim Business API network requires dev and an explicit regional account");
    }
    const parameter = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const vpc = parameter("VpcId", "AWS::EC2::VPC::Id", "VPC from the reviewed AI claim foundation");
    const subnet = parameter("BusinessSubnetId", "AWS::EC2::Subnet::Id", "Business private subnet from the foundation");
    const business = parameter("BusinessApiSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Dedicated Business API group with reviewed AWS and intake access");
    const proxy = parameter("CustomerProxySecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Dedicated customer web proxy group in the same VPC");
    const namespace = parameter("ClaimNamespaceId", "String", "Namespace ID output by the AI claim intake stack",
      "^ns-[a-z0-9]+$");
    const ecsArn = `arn:aws:ecs:${region}:${account}`;
    const cluster = parameter("ClusterArn", "String", "AI claim private cluster ARN from the foundation",
      `^${ecsArn}:cluster/foodtech-ai-claim-private-dev$`);
    const task = parameter("BusinessTaskDefinitionArn", "String", "Exact reviewed Business API task ARN",
      `^${ecsArn}:task-definition/${serviceName}:[1-9][0-9]*$`);
    const count = new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep zero until the private service start has been reviewed",
    });
    new CfnRule(this, "BusinessNetworkInputs", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "Business subnet must belong to the reviewed VPC" },
      { assert: Fn.conditionNot(Fn.conditionEquals(business, proxy)),
        assertDescription: "Business API and customer proxy must have distinct security groups" },
    ] });

    const proxyOut = new ec2.CfnSecurityGroupEgress(this, "CustomerProxyToBusiness", {
      groupId: proxy, destinationSecurityGroupId: business,
      ipProtocol: "tcp", fromPort: port, toPort: port, description: "Customer proxy to private Business API",
    });
    const businessIn = new ec2.CfnSecurityGroupIngress(this, "BusinessFromCustomerProxy", {
      groupId: business, sourceSecurityGroupId: proxy,
      ipProtocol: "tcp", fromPort: port, toPort: port, description: "Customer proxy only",
    });
    const records = new discovery.CfnService(this, "BusinessRecords", {
      name: dnsLabel, namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "BusinessService", {
      serviceName, cluster, taskDefinition: task, desiredCount: count.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0",
      deploymentController: { type: "ECS" },
      deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [business],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }],
      enableExecuteCommand: false,
    });
    service.addResourceDependency(proxyOut);
    service.addResourceDependency(businessIn);
    new CfnOutput(this, "CustomerClaimApiUpstream", { value: claimBusinessUpstream });
    new CfnOutput(this, "BusinessServiceArn", { value: service.ref });
    this.templateOptions.description = "Private customer web connectivity to the external AI Business API";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
