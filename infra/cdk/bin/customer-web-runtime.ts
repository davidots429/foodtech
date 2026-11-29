import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { claimBusinessUpstream } from "./ai-claim-business-network.js";
import { customerCoreApiHostname, customerCoreApiPort } from "./customer-core-runtime.js";

export const customerWebRepositoryName = "foodtech/customer-web-dev";
export const customerWebLogGroupName = "/foodtech/dev/customer-web";
const name = "foodtech-customer-web-dev";
const port = 8080;

export class CustomerWebRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { region, account } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Customer web requires dev and an explicit regional account");
    }
    const parameter = (key: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, key, { type, description, allowedPattern }).valueAsString;
    const mode = this.node.tryGetContext("customerWebRuntimeMode") ?? "service";
    if (mode !== "service" && mode !== "task-only") {
      throw new Error("Customer web runtime mode must be service or task-only");
    }
    const taskOnly = mode === "task-only";
    const network = taskOnly ? undefined : {
      vpc: parameter("VpcId", "AWS::EC2::VPC::Id", "Reviewed shared development VPC"),
      subnet: parameter("ProxySubnetId", "AWS::EC2::Subnet::Id", "Isolated subnet for the proxy"),
      proxyGroup: parameter("CustomerProxySecurityGroupId", "AWS::EC2::SecurityGroup::Id",
        "Dedicated customer proxy group from the claim foundation"),
      ingressGroup: parameter("CustomerIngressSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
        "Group of the reviewed HTTPS terminating load balancer"),
      coreGroup: parameter("CustomerCoreApiSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
        "Group of the existing customer login and application API"),
      targetGroup: parameter("CustomerIngressTargetGroupArn", "String",
        "Reviewed IP target group using HTTP 8080 and /healthz with success 204",
        `^arn:aws:elasticloadbalancing:${region}:${account}:targetgroup/[a-zA-Z0-9-]{1,32}/[0-9a-f]{16}$`),
      cluster: parameter("ClusterArn", "String", "Shared development ECS cluster",
        `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`),
    };
    const image = parameter("CustomerWebImageUri", "String", "Reviewed customer web image digest",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${customerWebRepositoryName}@sha256:[a-f0-9]{64}$`);
    const label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    const core = parameter("CustomerCoreApiHostname", "String", "Private DNS name for the existing customer API",
      taskOnly ? `^${customerCoreApiHostname.replaceAll(".", "[.]")}$` : `^${label}(?:[.]${label})*[.]internal$`);
    const corePort = new CfnParameter(this, "CustomerCoreApiPort", {
      type: "Number", minValue: taskOnly ? customerCoreApiPort : 1,
      maxValue: taskOnly ? customerCoreApiPort : 65535, description: "Private port of the existing customer API",
    });
    const desired = network && new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"], description: "Start only after deployment review",
    });
    const networkRules: (ec2.CfnSecurityGroupEgress | ec2.CfnSecurityGroupIngress)[] = [];
    if (network) {
      const { vpc, proxyGroup, ingressGroup, coreGroup } = network;
      new CfnRule(this, "CustomerWebNetworkInputs", { assertions: [
        { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
          assertDescription: "The proxy subnet must belong to the reviewed VPC" },
        ...[[proxyGroup, ingressGroup], [proxyGroup, coreGroup], [ingressGroup, coreGroup]].map(([one, other]) => ({
          assert: Fn.conditionNot(Fn.conditionEquals(one, other)),
          assertDescription: "Proxy, HTTPS ingress and core API groups must be different",
        })),
        { assert: Fn.conditionNot(Fn.conditionEquals(core, claimBusinessUpstream.split(":")[0])),
          assertDescription: "The existing customer API cannot be the dedicated AI claim API" },
      ] });
      const connect = (id: string, source: string, destination: string, tcpPort: number, description: string) => [
        new ec2.CfnSecurityGroupEgress(this, `${id}Egress`, {
          groupId: source, destinationSecurityGroupId: destination,
          ipProtocol: "tcp", fromPort: tcpPort, toPort: tcpPort, description,
        }),
        new ec2.CfnSecurityGroupIngress(this, `${id}Ingress`, {
          groupId: destination, sourceSecurityGroupId: source,
          ipProtocol: "tcp", fromPort: tcpPort, toPort: tcpPort, description,
        }),
      ];
      networkRules.push(
        ...connect("IngressToProxy", ingressGroup, proxyGroup, port, "HTTPS load balancer to the private proxy"),
        ...connect("ProxyToCore", proxyGroup, coreGroup, corePort.valueAsNumber, "Private existing customer API"),
      );
    }

    const log = new logs.LogGroup(this, "Logs", {
      logGroupName: customerWebLogGroupName, retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const execution = new iam.Role(this, "ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      } }),
    });
    const regional = { StringEquals: { "aws:RequestedRegion": region } };
    const permissions = [
      { actions: ["ecr:GetAuthorizationToken"], resource: "*" },
      { actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
        resource: `arn:aws:ecr:${region}:${account}:repository/${customerWebRepositoryName}` },
      { actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
        resource: `arn:aws:logs:${region}:${account}:log-group:${customerWebLogGroupName}:log-stream:app/web/*` },
    ];
    for (const { actions, resource } of permissions) {
      execution.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions: regional }));
    }

    const task = new ecs.CfnTaskDefinition(this, "ProxyTask", {
      family: name, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      executionRoleArn: execution.roleArn, cpu: "256", memory: "512", volumes: [{ name: "proxy-tmp" }],
      containerDefinitions: [{
        name: "web", image, essential: true, user: "101:101", readonlyRootFilesystem: true, privileged: false,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        mountPoints: [{ sourceVolume: "proxy-tmp", containerPath: "/tmp", readOnly: false }],
        portMappings: [{ containerPort: port, protocol: "tcp" }],
        environment: [
          { name: "FOODTECH_CUSTOMER_API_UPSTREAM", value: Fn.join(":", [core, corePort.valueAsString]) },
          { name: "FOODTECH_CLAIM_API_UPSTREAM", value: claimBusinessUpstream },
        ],
        healthCheck: {
          command: ["CMD", "wget", "-q", "-T", "3", "-O", "/dev/null", `http://127.0.0.1:${port}/healthz`],
          interval: 15, timeout: 5, retries: 3, startPeriod: 30,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": log.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
        } },
      }],
    });
    const service = network && desired && new ecs.CfnService(this, "ProxyService", {
      serviceName: name, cluster: network.cluster, taskDefinition: task.ref, desiredCount: desired.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0",
      deploymentController: { type: "ECS" },
      deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100, deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [network.subnet], securityGroups: [network.proxyGroup],
      } },
      loadBalancers: [{ targetGroupArn: network.targetGroup, containerName: "web", containerPort: port }],
      healthCheckGracePeriodSeconds: 30, enableExecuteCommand: false,
    });
    new CfnOutput(this, "CustomerWebTaskArn", { value: task.ref });
    if (service) {
      networkRules.forEach(rule => service.addResourceDependency(rule));
      new CfnOutput(this, "CustomerWebServiceArn", { value: service.ref });
    }
    this.templateOptions.description = taskOnly
      ? "Customer web task registration for development review without services or network resources"
      : "Private Fargate customer web proxy with reviewed HTTPS ingress";
    this.templateOptions.metadata = {
      AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" },
      ...(taskOnly ? { "com.aws.cloudformation.Context": {
        must: ["Reuse the image digest and both upstream values for the initial service-mode update",
          "Review service and network addition separately with DesiredCount set to zero"],
        ref: [{ at: "infra/cdk/README.md", has: "Customer web task-only transition" }],
      } } : {}),
    };
  }
}
