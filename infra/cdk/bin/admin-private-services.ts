import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";
import { adminPort } from "./admin-private-permissions.js";
import { adminApiDnsLabel, adminApiTaskFamily, adminApiUpstream, adminWebTaskFamily } from "./admin-private-tasks.js";

const adminWebDnsLabel = "admin-web";

export class AdminPrivateServicesStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Private administrator services require dev and an explicit regional account");
    }
    const parameter = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const vpc = parameter("VpcId", "AWS::EC2::VPC::Id", "VPC output of the reviewed AI claim foundation");
    const apiSubnet = parameter("BusinessSubnetId", "AWS::EC2::Subnet::Id", "Foundation private subnet for the BFF Cognito route");
    const webSubnet = parameter("IntakeSubnetId", "AWS::EC2::Subnet::Id", "Foundation isolated subnet for the administrator web");
    const group = (name: string) => parameter(name, "AWS::EC2::SecurityGroup::Id", "Dedicated reviewed Foundation output");
    const apiGroup = group("AdminApiSecurityGroupId");
    const webGroup = group("AdminWebSecurityGroupId");
    const regionArn = `arn:aws:ecs:${region}:${account}`;
    const cluster = parameter("ClusterArn", "String", "AI claim private Foundation cluster ARN",
      `^${regionArn}:cluster/foodtech-ai-claim-private-dev$`);
    const namespace = parameter("ClaimNamespaceId", "String", "Existing ai-claim.foodtech.internal private namespace in the Foundation VPC",
      "^ns-[a-z0-9]+$");
    const revision = (name: string, family: string) => parameter(name, "String", "Exact reviewed task definition ARN output",
      `^${regionArn}:task-definition/${family}:[1-9][0-9]*$`);
    const apiTask = revision("AdminApiTaskArn", adminApiTaskFamily);
    const webTask = revision("AdminWebTaskArn", adminWebTaskFamily);
    const desired = (name: string) => new CfnParameter(this, name, {
      type: "Number", default: 0, allowedValues: ["0", "1"], description: "Keep zero until private activation is reviewed",
    });
    const apiCount = desired("AdminApiDesiredCount");
    const webCount = desired("AdminWebDesiredCount");
    new CfnRule(this, "AdminServiceInputs", {
      assertions: [{
        assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "Both private service subnets must belong to the reviewed VPC",
      }, {
        assert: Fn.conditionNot(Fn.conditionEquals(apiSubnet, webSubnet)),
        assertDescription: "Administrator web must use the isolated subnet, separate from the BFF Cognito subnet",
      }, {
        assert: Fn.conditionNot(Fn.conditionEquals(apiGroup, webGroup)),
        assertDescription: "Administrator services must use their separate Foundation groups",
      }, {
        assert: Fn.conditionOr(Fn.conditionEquals(webCount.valueAsString, "0"), Fn.conditionEquals(apiCount.valueAsString, "1")),
        assertDescription: "Start the administrator BFF before the administrator web",
      }],
    });

    const service = (kind: "Api" | "Web", dnsLabel: string, family: string, task: string,
      subnet: string, securityGroup: string, count: number) => {
      const records = new discovery.CfnService(this, `Admin${kind}Records`, {
        name: dnsLabel, namespaceId: namespace,
        dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
        healthCheckCustomConfig: { failureThreshold: 1 },
      });
      const resource = new ecs.CfnService(this, `Admin${kind}Service`, {
        serviceName: family, cluster, taskDefinition: task, desiredCount: count,
        launchType: "FARGATE", platformVersion: "1.4.0", enableExecuteCommand: false,
        deploymentController: { type: "ECS" },
        deploymentConfiguration: {
          minimumHealthyPercent: 0, maximumPercent: 100,
          deploymentCircuitBreaker: { enable: true, rollback: true },
        },
        networkConfiguration: {
          awsvpcConfiguration: { assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [securityGroup] },
        },
        serviceRegistries: [{ registryArn: records.attrArn }],
      });
      new CfnOutput(this, `Admin${kind}ServiceArn`, { value: resource.ref });
      return resource;
    };
    const api = service("Api", adminApiDnsLabel, adminApiTaskFamily, apiTask, apiSubnet, apiGroup, apiCount.valueAsNumber);
    const web = service("Web", adminWebDnsLabel, adminWebTaskFamily, webTask, webSubnet, webGroup, webCount.valueAsNumber);
    web.addResourceDependency(api);
    new CfnOutput(this, "AdminApiUpstream", { value: adminApiUpstream });
    new CfnOutput(this, "AdminWebProbeOrigin", { value: `http://${adminWebDnsLabel}.${claimNamespaceName}:${adminPort}` });
    this.templateOptions.description = "Stopped private administrator services and Cloud Map registrations";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
