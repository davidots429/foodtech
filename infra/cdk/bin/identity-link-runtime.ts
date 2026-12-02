import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";
import { identityLinkExecutionRoleName, identityLinkTaskRoleName } from "./identity-link-access.js";
import { identityLinkTlsName } from "./identity-link-tls.js";

export const identityLinkOrigin = `https://identity-link.${claimNamespaceName}:8451`;
const taskFamily = "foodtech-identity-link-dev";
const logGroupName = "/foodtech/dev/identity-link";
const repository = "foodtech/business-api";

export function identityLinkTlsParameters(stack: Stack, peer: string, store: string) {
  const { region, account } = stack;
  const input = (name: string, allowedPattern: string, description: string) =>
    new CfnParameter(stack, `${peer}Tls${name}`, { type: "String", allowedPattern, description }).valueAsString;
  return {
    secret: input("MaterialArn", `^arn:aws:secretsmanager:${region}:${account}:secret:${store}-[A-Za-z0-9]{6}$`,
      "Complete ARN of the dedicated identity link TLS Secret"),
    version: input("VersionId", "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
      "Exact immutable TLS bundle version"),
    key: input("KeyArn", `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
      "Dedicated key for this identity link TLS Secret"),
  };
}

export class IdentityLinkRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { region, account } = this;
    if (stage !== "dev" || account !== "573693340100" || region !== "ap-southeast-2") {
      throw new Error("Identity link runtime requires the Foodtech Sydney development account");
    }
    const input = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const network = (name: string, type: string) => new CfnParameter(this, name, {
      type, description: "Reviewed private identity link foundation input",
    }).valueAsString;
    const vpc = network("VpcId", "AWS::EC2::VPC::Id");
    const subnet = network("IntakeSubnetId", "AWS::EC2::Subnet::Id");
    const group = network("IdentityLinkSecurityGroupId", "AWS::EC2::SecurityGroup::Id");
    const namespace = input("ClaimNamespaceId", "^ns-[a-z0-9]+$", "Existing private claim namespace in the reviewed VPC");
    const cluster = input("ClusterArn", `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`,
      "Existing private claim cluster");
    const image = input("IdentityLinkImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repository}@sha256:[a-f0-9]{64}$`,
      "Reviewed immutable Business API image with the identity link launcher");
    const roleId = input("IdentityLinkTaskRoleId", "^AROA[A-Z0-9]{17}$", "Role ID from the reviewed access stack");
    const taskRole = `arn:aws:iam::${account}:role/${identityLinkTaskRoleName}`;
    const bundle = identityLinkTlsParameters(this, "IdentityLink", identityLinkTlsName);
    new CfnRule(this, "IdentityLinkVpcInputs", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "Identity link subnet must belong to the reviewed VPC" },
    ] });

    const execution = new iam.Role(this, "ExecutionRole", {
      roleName: identityLinkExecutionRoleName,
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      }),
    });
    const regional = { "aws:RequestedRegion": region };
    const grant = (actions: string[], resource: string, equals: Record<string, string> = regional) =>
      execution.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions: { StringEquals: equals } }));
    grant(["ecr:GetAuthorizationToken"], "*");
    grant(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/${repository}`);
    grant(["logs:CreateLogStream", "logs:PutLogEvents"],
      `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:app/identity-link/*`);
    grant(["secretsmanager:GetSecretValue"], bundle.secret, { ...regional, "secretsmanager:VersionId": bundle.version });
    grant(["kms:Decrypt"], bundle.key, { ...regional, "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
      "kms:EncryptionContext:SecretARN": bundle.secret, "kms:EncryptionContext:SecretVersionId": bundle.version });
    const logGroup = new logs.LogGroup(this, "Logs", {
      logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const desired = new CfnParameter(this, "DesiredCount", { type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep stopped until the private identity link service start is approved" });
    const env = {
      FOODTECH_SERVICE: "identity-link", FOODTECH_STAGE: stage,
      FOODTECH_IDENTITY_LINK_ENABLED: "true", FOODTECH_IDENTITY_LINK_BIND_HOST: "0.0.0.0",
      FOODTECH_IDENTITY_LINK_ROLE_ARN: taskRole, FOODTECH_IDENTITY_LINK_ROLE_ID: roleId,
      AWS_STS_REGIONAL_ENDPOINTS: "regional", PYTHONDONTWRITEBYTECODE: "1",
    };
    const fields = {
      SERVER_CERT: "server_cert_pem", SERVER_KEY: "server_key_pem",
      CLIENT_CA: "client_ca_pem", CLIENT_CERT: "client_cert_pem",
    };
    const task = new ecs.CfnTaskDefinition(this, "Task", {
      family: taskFamily, cpu: "256", memory: "512", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      executionRoleArn: execution.roleArn, taskRoleArn: taskRole, volumes: [{ name: "tls" }],
      containerDefinitions: [{
        name: "identity-link", image, essential: true, user: "10001:10001", readonlyRootFilesystem: true,
        privileged: false, linuxParameters: { capabilities: { drop: ["ALL"] } }, stopTimeout: 30,
        mountPoints: [{ sourceVolume: "tls", containerPath: "/run/foodtech-tls", readOnly: false }],
        portMappings: [{ containerPort: 8451, protocol: "tcp" }],
        environment: Object.entries(env).map(([name, value]) => ({ name, value })),
        secrets: Object.entries(fields).map(([name, field]) => ({
          name: `FOODTECH_IDENTITY_LINK_${name}_PEM`, valueFrom: Fn.join("", [bundle.secret, `:${field}::`, bundle.version]),
        })),
        healthCheck: {
          command: ["CMD", "python", "-c",
            "import socket; socket.create_connection(('127.0.0.1', 8451), timeout=3).close()"],
          interval: 15, timeout: 5, retries: 3, startPeriod: 30,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": logGroup.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
        } },
      }],
    });
    const records = new discovery.CfnService(this, "PrivateRecords", {
      name: "identity-link", namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "Service", {
      serviceName: taskFamily, cluster, taskDefinition: task.ref, desiredCount: desired.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0", enableExecuteCommand: false,
      deploymentController: { type: "ECS" }, deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100, deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [group],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }],
    });
    new CfnOutput(this, "IdentityLinkExecutionRoleArn", { value: execution.roleArn });
    new CfnOutput(this, "IdentityLinkOrigin", { value: identityLinkOrigin });
    new CfnOutput(this, "IdentityLinkTaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "IdentityLinkServiceArn", { value: service.ref });
    this.templateOptions.description = "Stopped private identity link listener for the Sydney development account";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
