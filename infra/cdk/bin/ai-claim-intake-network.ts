import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";

export const claimNamespaceName = "ai-claim.foodtech.internal";
const serviceName = "foodtech-ai-claim-intake-dev";
const servicePort = 8443;
export const claimIntakeOrigin = `https://intake.${claimNamespaceName}:${servicePort}`;

export class AiClaimPrivateNamespaceStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim private namespace requires dev and an explicit regional account");
    }
    const vpc = new CfnParameter(this, "VpcId", {
      type: "AWS::EC2::VPC::Id", description: "Reviewed AI claim foundation VPC with private DNS",
    }).valueAsString;
    const namespace = new discovery.CfnPrivateDnsNamespace(this, "Namespace", { vpc, name: claimNamespaceName });
    new CfnOutput(this, "ClaimNamespaceId", { value: namespace.attrId });
    new CfnOutput(this, "ClaimNamespaceHostedZoneId", { value: namespace.attrHostedZoneId });
    new CfnOutput(this, "ClaimNamespaceVpcId", { value: vpc });
    this.templateOptions.description = "Standalone private service discovery for the development AI claim VPC";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}

export class AiClaimIntakeNetworkStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string, useExistingNamespace = false) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim intake network requires dev and an explicit regional account");
    }

    const param = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const vpc = param("VpcId", "AWS::EC2::VPC::Id", "Existing development VPC with private DNS");
    const subnet = param("IntakeSubnetId", "AWS::EC2::Subnet::Id", "Existing private subnet for the intake task");
    const business = param("BusinessApiSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Security group dedicated to the client Business API");
    const endpoints = param("EndpointSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Security group of reviewed private AWS interface endpoints in the development VPC");
    const prefix = (name: string) => param(`${name}PrefixListId`, "String",
      `Regional AWS-managed ${name} gateway endpoint prefix list`, "^pl-(?:[a-f0-9]{8}|[a-f0-9]{17})$");
    const s3 = prefix("S3"), dynamo = prefix("DynamoDb");
    const ecsArn = `arn:aws:ecs:${region}:${account}`;
    const cluster = param("ClusterArn", "String", "Existing reviewed development Fargate cluster",
      `^${ecsArn}:cluster/foodtech-[a-z0-9-]+-dev$`);
    const revision = param("IntakeTaskDefinitionArn", "String", "Exact prepared intake task revision",
      `^${ecsArn}:task-definition/${serviceName}:[1-9][0-9]*$`);
    const desiredCount = new CfnParameter(this, "DesiredCount", {
      type: "Number", allowedValues: ["0", "1"], default: 0,
      description: "Keep zero until the development network and task start have been reviewed",
    });
    new CfnRule(this, "PrivateNetworkParameters", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"),
          Fn.refAll("AWS::EC2::VPC::Id")),
        assertDescription: "The intake subnet must belong to the DNS namespace VPC" },
      { assert: Fn.conditionNot(Fn.conditionEquals(business, endpoints)),
        assertDescription: "Business and AWS interface endpoints must use distinct security groups" },
      { assert: Fn.conditionNot(Fn.conditionEquals(s3, dynamo)),
        assertDescription: "S3 and DynamoDB must use their own regional prefix lists" },
    ] });

    const intakeGroup = new ec2.CfnSecurityGroup(this, "IntakeSecurityGroup", {
      vpcId: vpc,
      groupDescription: "Private Business API mTLS ingress for AI claim intake",
      securityGroupIngress: [{
        ipProtocol: "tcp", fromPort: servicePort, toPort: servicePort, sourceSecurityGroupId: business,
        description: "Business API only",
      }],
      securityGroupEgress: [
        { ipProtocol: "tcp", fromPort: 443, toPort: 443, destinationSecurityGroupId: endpoints,
          description: "Reviewed AWS interface endpoints" },
        { ipProtocol: "tcp", fromPort: 443, toPort: 443, destinationPrefixListId: s3,
          description: "ECR image layers over the S3 gateway endpoint" },
        { ipProtocol: "tcp", fromPort: 443, toPort: 443, destinationPrefixListId: dynamo,
          description: "DynamoDB gateway endpoint" },
      ],
    });
    const businessEgress = new ec2.CfnSecurityGroupEgress(this, "BusinessToIntake", {
      groupId: business, destinationSecurityGroupId: intakeGroup.attrGroupId,
      ipProtocol: "tcp", fromPort: servicePort, toPort: servicePort,
      description: "Allow Business API to connect to the AI claim intake",
    });
    const endpointIngress = new ec2.CfnSecurityGroupIngress(this, "IntakeToEndpoints", {
      groupId: endpoints, sourceSecurityGroupId: intakeGroup.attrGroupId,
      ipProtocol: "tcp", fromPort: 443, toPort: 443,
      description: "Accept AWS API TLS from the AI claim intake",
    });

    const namespaceId = useExistingNamespace
      ? param("ExistingClaimNamespaceId", "String", "Reviewed ai-claim.foodtech.internal private namespace in the same VPC",
        "^ns-[a-z0-9]+$")
      : new discovery.CfnPrivateDnsNamespace(this, "Namespace", { vpc, name: claimNamespaceName }).attrId;
    const records = new discovery.CfnService(this, "IntakeRecords", {
      name: "intake", namespaceId,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "IntakeService", {
      serviceName, cluster, taskDefinition: revision,
      desiredCount: desiredCount.valueAsNumber, launchType: "FARGATE", platformVersion: "1.4.0",
      deploymentController: { type: "ECS" },
      deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: {
        awsvpcConfiguration: {
          assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [intakeGroup.attrGroupId],
        },
      },
      serviceRegistries: [{ registryArn: records.attrArn }],
      enableExecuteCommand: false,
    });
    service.addResourceDependency(businessEgress);
    service.addResourceDependency(endpointIngress);
    new CfnOutput(this, "ClaimNamespaceId", { value: namespaceId });
    new CfnOutput(this, "IntakeOrigin", { value: claimIntakeOrigin });
    new CfnOutput(this, "IntakeSecurityGroupId", { value: intakeGroup.attrGroupId });
    new CfnOutput(this, "IntakeServiceArn", { value: service.ref });
    this.templateOptions.description = "Private development connectivity to the external AI claim intake";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
