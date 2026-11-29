import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import {
  customerChatInferenceExecutionRole, customerChatInferenceLabel, customerChatInferenceLogGroup,
  customerChatInferenceLogStreams, customerChatInferenceOrigin, customerChatInferencePort, customerChatManagedInferenceMode,
  customerChatModelRepository, customerChatServerFields, customerChatTlsInjection, customerChatTlsParameters,
} from "./customer-chat-network-contract.js";
import { customerChatInferenceTlsName } from "./customer-chat-tls.js";

const serviceName = "foodtech-customer-chat-inference-dev";
const relayRepository = "foodtech/ai-gateway";
const model = "llama3.1:8b";
const modelManifest = "/opt/foodtech/ollama-models/manifests/registry.ollama.ai/library/llama3.1/8b";
const modelManifestSha = "3fc95d284915704cf140b825abf5150af0d32fde95f55c081c9602d49d4547c0";
const relayStorage = "/run/foodtech-tls";
const ollamaStorage = "/run/foodtech-ollama";

export class CustomerChatInferenceRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Customer chat inference requires dev and an explicit regional account");
    }
    if (this.node.tryGetContext("includeCustomerLocalChat") !== "true" ||
        this.node.tryGetContext("customerChatInferenceMode") !== customerChatManagedInferenceMode) {
      throw new Error("Customer chat inference runtime requires the managed-fargate lane");
    }

    const preloadEnabled = this.node.tryGetContext("includeCustomerChatInferencePreload") === "true";
    const input = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const image = (name: string, repository: string) => input(name, "String", "Reviewed immutable image digest",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repository}@sha256:[a-f0-9]{64}$`);
    const relayImage = image("RelayImageUri", relayRepository);
    const modelImage = image("OllamaImageUri", customerChatModelRepository);
    const tls = customerChatTlsParameters(this, "ChatInference", customerChatInferenceTlsName);
    const vpc = input("VpcId", "AWS::EC2::VPC::Id", "Existing reviewed private claim VPC");
    const subnet = input("IntakeSubnetId", "AWS::EC2::Subnet::Id", "Isolated single-AZ subnet from the foundation");
    const group = input("CustomerChatInferenceSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Dedicated managed inference group from the reviewed foundation");
    const cluster = input("ClusterArn", "String", "Existing private ECS cluster from the reviewed foundation",
      `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`);
    const namespace = input("ClaimNamespaceId", "String", "Private Cloud Map namespace from the intake network",
      "^ns-[a-z0-9]+$");
    const count = new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep stopped until the bounded CPU test and service start are reviewed",
    });
    new CfnRule(this, "InferenceNetworkInputs", { assertions: [{
      assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
      assertDescription: "Inference subnet must be in the reviewed VPC",
    }] });

    const execution = new iam.Role(this, "ExecutionRole", {
      roleName: customerChatInferenceExecutionRole,
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      }),
    });
    const regional = { "aws:RequestedRegion": region };
    const grant = (actions: string[], resources: string[], extra: Record<string, string> = {}) =>
      execution.addToPolicy(new iam.PolicyStatement({ actions, resources,
        conditions: { StringEquals: { ...regional, ...extra } } }));
    const logGroup = new logs.LogGroup(this, "Logs", {
      logGroupName: customerChatInferenceLogGroup, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    grant(["ecr:GetAuthorizationToken"], ["*"]);
    grant(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      [relayRepository, customerChatModelRepository].map(name => `arn:aws:ecr:${region}:${account}:repository/${name}`));
    grant(["logs:CreateLogStream", "logs:PutLogEvents"], customerChatInferenceLogStreams.map(stream =>
      `arn:aws:logs:${region}:${account}:log-group:${customerChatInferenceLogGroup}:log-stream:${stream}`));
    grant(["secretsmanager:GetSecretValue"], [tls.secret], { "secretsmanager:VersionId": tls.version });
    grant(["kms:Decrypt"], [tls.key!], {
      "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
      "kms:EncryptionContext:SecretARN": tls.secret, "kms:EncryptionContext:SecretVersionId": tls.version,
    });

    const container = (name: string, uri: string, user: string, directory: string,
      env: Record<string, string>): ecs.CfnTaskDefinition.ContainerDefinitionProperty => ({
      name, image: uri, user, essential: true, readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
      linuxParameters: { capabilities: { drop: ["ALL"] } },
      mountPoints: [{ sourceVolume: `${name}-runtime`, containerPath: directory, readOnly: false }],
      environment: Object.entries(env).map(([key, value]) => ({ name: key, value })),
      logConfiguration: { logDriver: "awslogs", options: {
        "awslogs-group": logGroup.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": name,
      } },
    });
    const ollama = container("ollama", modelImage, "65532:65532", ollamaStorage, {
      OLLAMA_HOST: "127.0.0.1:11434", OLLAMA_NO_CLOUD: "1", OLLAMA_NOPRUNE: "1",
      OLLAMA_MAX_LOADED_MODELS: "1", OLLAMA_NUM_PARALLEL: "1", OLLAMA_DEBUG: "0",
      ...(preloadEnabled ? { OLLAMA_KEEP_ALIVE: "-1" } : {}),
    });
    const port = customerChatInferencePort;
    const relay = container("relay", relayImage, "10001:10001", relayStorage, {
      FOODTECH_SERVICE: "customer-chat-inference", FOODTECH_CUSTOMER_CHAT_INFERENCE_ENABLED: "true",
      FOODTECH_CUSTOMER_CHAT_INFERENCE_BIND_HOST: "0.0.0.0", FOODTECH_CUSTOMER_CHAT_INFERENCE_PORT: String(port),
      PYTHONDONTWRITEBYTECODE: "1", TMPDIR: relayStorage,
      ...(preloadEnabled ? { FOODTECH_CUSTOMER_CHAT_INFERENCE_PRELOAD_ENABLED: "true" } : {}),
    });
    const task = new ecs.CfnTaskDefinition(this, "InferenceTask", {
      family: serviceName, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      executionRoleArn: execution.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      cpu: "4096", memory: "12288",
      volumes: [{ name: "ollama-runtime" }, { name: "relay-runtime" }],
      containerDefinitions: [{
        ...ollama,
        healthCheck: {
          command: ["CMD-SHELL",
            `printf '%s  %s\\n' '${modelManifestSha}' '${modelManifest}' | sha256sum -c - >/dev/null && /bin/ollama show ${model} >/dev/null`],
          interval: 20, retries: 3, timeout: 5, startPeriod: 60,
        },
      }, {
        ...relay,
        dependsOn: [{ containerName: "ollama", condition: "HEALTHY" }],
        portMappings: [{ containerPort: port, protocol: "tcp" }],
        secrets: customerChatTlsInjection(tls, "INFERENCE_", customerChatServerFields),
        healthCheck: {
          command: preloadEnabled
            ? ["CMD", "python", "-m", "foodtech_ai_gateway.customer_chat_preload"]
            : ["CMD", "python", "-c",
              `import socket; socket.create_connection(("127.0.0.1", ${port}), timeout=3).close()`],
          interval: 15, timeout: 5, retries: 3, startPeriod: preloadEnabled ? 60 : 45,
        },
      }],
    });
    task.node.addDependency(execution.node.findChild("DefaultPolicy"));
    const records = new discovery.CfnService(this, "InferenceRecords", {
      name: customerChatInferenceLabel, namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "InferenceService", {
      serviceName, cluster, taskDefinition: task.ref, desiredCount: count.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0", enableExecuteCommand: false,
      deploymentController: { type: "ECS" },
      deploymentConfiguration: { minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true } },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [group],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }],
    });
    task.addMetadata("com.aws.cloudformation.Context", {
      why: "Run role-free private CPU inference behind the customer chat relay",
      must: ["Review the baked model and OCI image digests", "Keep the service stopped until the bounded trial is approved"],
    });
    new CfnOutput(this, "CustomerChatInferenceOrigin", { value: customerChatInferenceOrigin });
    new CfnOutput(this, "InferenceTaskArn", { value: task.ref });
    new CfnOutput(this, "InferenceServiceArn", { value: service.ref });
    this.templateOptions.description = "Stopped private role-free Ollama task for the customer chat CPU trial";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
