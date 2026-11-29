import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";
import { credentialRegistrationLogGroup, credentialRegistrationPort, credentialRegistrationRepository, credentialRegistrationRolePattern,
  credentialRegistrationTlsName } from "./credential-registration-network-contract.js";

const serviceName = "foodtech-credential-registration-dev";
const dnsLabel = "registration";
const tlsDirectory = "/run/foodtech-tls";

export class CredentialRegistrationRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Credential registration runtime requires dev and an explicit regional account");
    }

    const parameter = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const input = (name: string, pattern: string, description: string) => parameter(name, "String", description, pattern);
    const image = input("RegistrationImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${credentialRegistrationRepository}@sha256:[a-f0-9]{64}$`,
      "Reviewed registration image digest from the dedicated ECR repository");
    const secret = input("RegistrationTlsMaterialArn",
      `^arn:aws:secretsmanager:${region}:${account}:secret:${credentialRegistrationTlsName}-[A-Za-z0-9]{6}$`,
      "Complete server TLS Secret ARN from the TLS stack");
    const version = input("RegistrationTlsVersionId", "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
      "Exact reviewed UUIDv4 server TLS bundle version");
    const kmsKey = (name: string, description: string) => input(name,
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`, description);
    const tlsKey = kmsKey("RegistrationTlsKeyArn", "Dedicated server TLS storage key ARN");
    const storageKey = kmsKey("CredentialStorageKeyArn", "Existing credential Vault storage key ARN");
    const transferKey = kmsKey("CredentialTransferKeyArn", "Existing Vault RSA 4096 transfer key ARN");
    const hmacKey = kmsKey("CredentialPseudonymKeyArn", "Existing Vault HMAC key ARN");
    const transferVersion = input("CredentialTransferKeyVersion", "^[A-Za-z0-9._-]{1,32}$",
      "Reviewed active transfer key version");
    const hmacVersion = input("CredentialPseudonymKeyVersion", "^[A-Za-z0-9._-]{1,64}$",
      "Reviewed active pseudonym key version");
    const taskRole = input("CredentialRegistrationTaskRoleArn", credentialRegistrationRolePattern(account),
      "Exact CredentialRegistrationTaskRoleArn output from the existing development Vault stack");
    const vpc = parameter("VpcId", "AWS::EC2::VPC::Id", "Existing development VPC for the private namespace");
    const subnet = parameter("IntakeSubnetId", "AWS::EC2::Subnet::Id", "Isolated subnet from the private foundation");
    const group = parameter("CredentialRegistrationSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
      "Dedicated registration group from the private foundation");
    const namespace = input("ClaimNamespaceId", "^ns-[a-z0-9]+$", "Existing ai-claim.foodtech.internal private namespace");
    const cluster = input("ClusterArn", `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`,
      "Existing development cluster from the private foundation");

    new CfnRule(this, "RegistrationRuntimeInputs", { assertions: [
      { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [vpc]),
        assertDescription: "The isolated registration subnet must belong to the reviewed VPC" },
      ...[[storageKey, transferKey], [storageKey, hmacKey], [transferKey, hmacKey],
        [tlsKey, storageKey], [tlsKey, transferKey], [tlsKey, hmacKey]].map(([left, right]) => ({
        assert: Fn.conditionNot(Fn.conditionEquals(left, right)),
        assertDescription: "Registration TLS, storage, transfer and pseudonym keys must be distinct",
      })),
    ] });

    const execution = new iam.Role(this, "ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      }),
    });
    const regional = { "aws:RequestedRegion": region };
    const allow = (actions: string[], resource: string, conditions: Record<string, string> = regional) =>
      execution.addToPolicy(new iam.PolicyStatement({
        actions, resources: [resource], conditions: { StringEquals: conditions },
      }));
    const logGroup = new logs.LogGroup(this, "Logs", {
      logGroupName: credentialRegistrationLogGroup, retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    allow(["ecr:GetAuthorizationToken"], "*");
    allow(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/${credentialRegistrationRepository}`);
    allow(["logs:CreateLogStream", "logs:PutLogEvents"],
      `arn:aws:logs:${region}:${account}:log-group:${credentialRegistrationLogGroup}:log-stream:app/registration/*`);
    allow(["secretsmanager:GetSecretValue"], secret, {
      ...regional, "secretsmanager:VersionId": version,
    });
    allow(["kms:Decrypt"], tlsKey, {
      ...regional, "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
      "kms:EncryptionContext:SecretARN": secret, "kms:EncryptionContext:SecretVersionId": version,
    });

    const variables = {
      FOODTECH_SERVICE: "credential-registration",
      FOODTECH_STAGE: stage,
      FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
      FOODTECH_REGISTRATION_BIND_HOST: "0.0.0.0",
      FOODTECH_REGISTRATION_PORT: String(credentialRegistrationPort),
      FOODTECH_CREDENTIAL_VAULT_TABLE: "foodtech-ai-credential-vault-dev",
      FOODTECH_AI_REGISTRY_TABLE: "foodtech-ai-execution-registry-dev",
      FOODTECH_AUTH_TABLE: "foodtech-auth-sessions-dev",
      FOODTECH_CREDENTIAL_STORAGE_KEY_ARN: storageKey,
      FOODTECH_CREDENTIAL_TRANSFER_KEY_ARN: transferKey,
      FOODTECH_CREDENTIAL_TRANSFER_KEY_VERSION: transferVersion,
      FOODTECH_CREDENTIAL_HMAC_KEY_ARN: hmacKey,
      FOODTECH_CREDENTIAL_HMAC_KEY_VERSION: hmacVersion,
      TMPDIR: tlsDirectory,
      PYTHONDONTWRITEBYTECODE: "1",
    };
    const fields = {
      FOODTECH_TLS_SERVER_CERT_PEM: "server_cert_pem",
      FOODTECH_TLS_SERVER_KEY_PEM: "server_key_pem",
      FOODTECH_TLS_BUSINESS_CA_PEM: "business_ca_pem",
    };
    const task = new ecs.CfnTaskDefinition(this, "RegistrationTask", {
      family: serviceName, cpu: "512", memory: "1024", requiresCompatibilities: ["FARGATE"],
      networkMode: "awsvpc", runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      taskRoleArn: taskRole, executionRoleArn: execution.roleArn,
      volumes: [{ name: "tls" }],
      containerDefinitions: [{
        name: "registration", image, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        mountPoints: [{ sourceVolume: "tls", containerPath: tlsDirectory, readOnly: false }],
        portMappings: [{ containerPort: credentialRegistrationPort, protocol: "tcp" }],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        secrets: Object.entries(fields).map(([name, field]) => ({
          name, valueFrom: Fn.join("", [secret, `:${field}::`, version]),
        })),
        healthCheck: {
          command: ["CMD", "python", "-c",
            `import socket; socket.create_connection(('127.0.0.1', ${credentialRegistrationPort}), timeout=3).close()`],
          interval: 15, timeout: 5, retries: 3, startPeriod: 30,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": logGroup.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
        } },
      }],
    });

    const desired = new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep stopped until the credential registration service start is reviewed",
    });
    const records = new discovery.CfnService(this, "RegistrationRecords", {
      name: dnsLabel, namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "RegistrationService", {
      serviceName, cluster, taskDefinition: task.ref, desiredCount: desired.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0", enableExecuteCommand: false,
      deploymentController: { type: "ECS" },
      deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [group],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }],
    });
    new CfnOutput(this, "RegistrationTaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "RegistrationServiceArn", { value: service.ref });
    new CfnOutput(this, "CredentialRegistrationOrigin", {
      value: `https://${dnsLabel}.${claimNamespaceName}:${credentialRegistrationPort}`,
    });
    this.templateOptions.description = "Stopped private development credential registration service";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
