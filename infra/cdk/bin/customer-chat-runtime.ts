import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { readFileSync } from "node:fs";
import { join } from "node:path";
import {
  customerChatClientFields, customerChatGatewayLabel, customerChatGatewayLogGroup, customerChatGatewayOrigin,
  customerChatGatewayPort, customerChatInferenceOrigin, customerChatServerFields, customerChatTlsInjection,
  customerChatTlsParameters,
} from "./customer-chat-network-contract.js";
import { customerChatGatewayInferenceTlsName, customerChatGatewayTlsName } from "./customer-chat-tls.js";
import { customerCoreKeyConditions } from "./customer-core-runtime.js";

const serviceName = "foodtech-customer-chat-gateway-dev";
const registryName = "foodtech-ai-execution-registry-dev";
const authName = "foodtech-auth-sessions-dev";
const repositoryName = "foodtech/ai-gateway";
const logStream = `${customerChatGatewayLogGroup}:log-stream:chat/gateway/*`;

export class CustomerChatRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Customer chat runtime requires dev and an explicit regional account");
    }

    const input = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const string = (name: string, pattern: string, description: string) => input(name, "String", description, pattern);
    const image = string("ChatGatewayImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repositoryName}@sha256:[a-f0-9]{64}$`,
      "Reviewed customer chat Gateway image digest");
    const gateway = customerChatTlsParameters(this, "ChatGateway", customerChatGatewayTlsName);
    const inference = customerChatTlsParameters(this, "ChatGatewayInference", customerChatGatewayInferenceTlsName);
    const vpc = input("VpcId", "AWS::EC2::VPC::Id", "Existing reviewed private claim VPC");
    const subnet = input("IntakeSubnetId", "AWS::EC2::Subnet::Id", "Isolated subnet from the reviewed foundation");
    const group = input("CustomerChatGatewaySecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Dedicated customer chat Gateway group from the reviewed foundation");
    const cluster = string("ClusterArn", `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`,
      "Existing private ECS cluster from the reviewed foundation");
    const namespace = string("ClaimNamespaceId", "^ns-[a-z0-9]+$", "Private Cloud Map namespace from the intake network");
    const autoProvision = new CfnParameter(this, "FreeTrialAutoProvision", {
      type: "String", allowedValues: ["false", "true"], default: "false",
      description: "Create each customer's initial monthly call allowance only after review",
    }).valueAsString;
    const calls = new CfnParameter(this, "FreeTrialMonthlyCalls", {
      type: "String", default: "0", allowedPattern: "^(?:0|[1-9][0-9]{0,5}|1000000)$",
      description: "Explicit monthly call count when automatic provisioning is enabled",
    }).valueAsString;
    const count = new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep stopped until certificates, roles, inference host and service start are reviewed",
    });
    new CfnRule(this, "RuntimeInputs", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "Gateway subnet must be in the reviewed VPC" },
      { assert: Fn.conditionNot(Fn.conditionEquals(gateway.key!, inference.key!)),
        assertDescription: "Server-side and inference-client TLS storage keys must differ" },
      { assert: Fn.conditionOr(Fn.conditionEquals(autoProvision, "false"), Fn.conditionNot(Fn.conditionEquals(calls, "0"))),
        assertDescription: "Automatic monthly allowance requires an explicitly selected positive call count" },
    ] });

    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: trust() });
    const taskRole = new iam.Role(this, "TaskRole", { assumedBy: trust() });
    const regionScope = { "aws:RequestedRegion": region };
    const allow = (role: iam.Role, actions: string[], resource: string,
      conditions: Record<string, object> = { StringEquals: regionScope }) =>
      role.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
    const groupLogs = new logs.LogGroup(this, "Logs", {
      logGroupName: customerChatGatewayLogGroup, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    allow(execution, ["ecr:GetAuthorizationToken"], "*");
    allow(execution, ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/${repositoryName}`);
    allow(execution, ["logs:CreateLogStream", "logs:PutLogEvents"], `arn:aws:logs:${region}:${account}:log-group:${logStream}`);
    for (const bundle of [gateway, inference]) {
      allow(execution, ["secretsmanager:GetSecretValue"], bundle.secret, { StringEquals: {
        ...regionScope, "secretsmanager:VersionId": bundle.version,
      } });
      allow(execution, ["kms:Decrypt"], bundle.key!, { StringEquals: {
        ...regionScope, "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
        "kms:EncryptionContext:SecretARN": bundle.secret, "kms:EncryptionContext:SecretVersionId": bundle.version,
      } });
    }

    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/${name}`;
    const uuid = "????????-????-????-????-????????????";
    const run = `CHATEXEC#${uuid}`, active = `CHATACTIVE#${uuid}`;
    const tenantLimit = `LIMIT#????-??#TENANT#${uuid}`;
    const allLimits = [tenantLimit, "LIMIT#????-??#PROVIDER#ollama", "LIMIT#????-??#PROJECT#GLOBAL"];
    const model = "MODEL#llama3.1:8b";
    const registryActions = (actions: string[], keys: string[],
      operation: "read" | "mutation" | "condition-check") =>
      allow(taskRole, actions, table(registryName), customerCoreKeyConditions(keys, regionScope, operation));
    const readAttributes = JSON.parse(readFileSync(
      join(__dirname, "../../../packages/contracts/src/foodtech_contracts/customer_chat_registry_read.json"), "utf8",
    )) as Record<"EXEC" | "ACTIVE" | "MODEL" | "TENANT_LIMIT" | "SHARED_LIMIT", string[]>;
    const projectedRead = (keys: string[], attributes: string[]) =>
      allow(taskRole, ["dynamodb:GetItem"], table(registryName), {
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": keys },
        "ForAllValues:StringEquals": { "dynamodb:Attributes": attributes },
        Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false", "dynamodb:EnclosingOperation": "true" },
        StringEquals: { ...regionScope, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
      });
    projectedRead([run], readAttributes.EXEC);
    projectedRead([active], readAttributes.ACTIVE);
    projectedRead([model], readAttributes.MODEL);
    projectedRead([tenantLimit], readAttributes.TENANT_LIMIT);
    projectedRead(allLimits.slice(1), readAttributes.SHARED_LIMIT);
    registryActions(["dynamodb:PutItem"], [run, active], "mutation");
    registryActions(["dynamodb:UpdateItem"], [run], "mutation");
    const tenantLimitConditions = customerCoreKeyConditions([tenantLimit], regionScope, "mutation");
    allow(taskRole, ["dynamodb:UpdateItem"], table(registryName), {
      ...tenantLimitConditions,
      "ForAllValues:StringEquals": {
        "dynamodb:Attributes": ["pk", "sk", "version", "remaining_usd", "calls_remaining", "period", "origin"],
      },
      Null: { ...tenantLimitConditions.Null, "dynamodb:Attributes": "false" },
    });
    registryActions(["dynamodb:DeleteItem"], [active], "mutation");
    registryActions(["dynamodb:ConditionCheckItem"], [model, ...allLimits.slice(1)], "condition-check");
    allow(taskRole, ["dynamodb:ConditionCheckItem"], table(authName),
      customerCoreKeyConditions([`USER#${uuid}`], regionScope, "condition-check"));

    const port = customerChatGatewayPort;
    const tlsDirectory = "/run/foodtech-tls";
    const variables = {
      FOODTECH_SERVICE: "customer-chat-gateway", FOODTECH_STAGE: stage,
      FOODTECH_CUSTOMER_CHAT_ENABLED: "true", FOODTECH_CUSTOMER_CHAT_BIND_HOST: "0.0.0.0",
      FOODTECH_CUSTOMER_CHAT_PORT: String(port), FOODTECH_CUSTOMER_CHAT_INFERENCE_ORIGIN: customerChatInferenceOrigin,
      FOODTECH_AI_REGISTRY_TABLE: registryName, FOODTECH_AUTH_TABLE: authName,
      FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true", FOODTECH_FREE_TRIAL_AUTO_PROVISION: autoProvision,
      FOODTECH_FREE_TRIAL_MONTHLY_CALLS: calls, FOODTECH_FREE_TRIAL_MONTHLY_USD: "0",
      PYTHONDONTWRITEBYTECODE: "1", TMPDIR: tlsDirectory,
    };
    const task = new ecs.CfnTaskDefinition(this, "ChatTask", {
      family: serviceName, cpu: "512", memory: "1024", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      taskRoleArn: taskRole.roleArn, executionRoleArn: execution.roleArn, volumes: [{ name: "tls" }],
      containerDefinitions: [{
        name: "gateway", image, user: "10001:10001", essential: true, readonlyRootFilesystem: true, privileged: false,
        stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
        mountPoints: [{ sourceVolume: "tls", containerPath: tlsDirectory, readOnly: false }],
        portMappings: [{ containerPort: port, protocol: "tcp" }],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        secrets: [
          ...customerChatTlsInjection(gateway, "", customerChatServerFields),
          ...customerChatTlsInjection(inference, "INFERENCE_", customerChatClientFields),
        ],
        healthCheck: {
          command: ["CMD", "python", "-c",
            `import socket; socket.create_connection(("127.0.0.1", ${port}), timeout=3).close()`],
          interval: 15, timeout: 5, retries: 3, startPeriod: 45,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": groupLogs.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "chat",
        } },
      }],
    });
    task.node.addDependency(taskRole.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    const records = new discovery.CfnService(this, "ChatRecords", {
      name: customerChatGatewayLabel, namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "ChatService", {
      serviceName, cluster, taskDefinition: task.ref, desiredCount: count.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0",
      deploymentController: { type: "ECS" },
      deploymentConfiguration: { minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true } },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [group],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }], enableExecuteCommand: false,
    });
    new CfnOutput(this, "ChatGatewayOrigin", { value: customerChatGatewayOrigin });
    new CfnOutput(this, "ChatGatewayTaskArn", { value: task.ref });
    new CfnOutput(this, "ChatGatewayServiceArn", { value: service.ref });
    this.templateOptions.description = "Stopped private customer chat Gateway for the reviewed role-free inference host";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
