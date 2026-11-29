import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { aiClaimIntake } from "./ai-claim-intake.js";
import { claimIntakeTlsName } from "./ai-claim-intake-tls.js";

export class AiClaimIntakeTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim intake task requires dev and an explicit regional account");
    }

    const parameter = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const image = parameter("IntakeImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/foodtech/ai-gateway@sha256:[a-f0-9]{64}$`,
      "Reviewed Gateway image digest");
    const secret = parameter("IntakeTlsBundleArn",
      `^arn:aws:secretsmanager:${region}:${account}:secret:${claimIntakeTlsName}-[A-Za-z0-9]{6}$`,
      "Complete ARN of the intake server TLS bundle");
    const key = parameter("IntakeTlsKeyArn",
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$`,
      "KMS key protecting the intake server TLS bundle");
    const version = parameter("IntakeTlsVersion",
      "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
      "Immutable intake server TLS bundle version");
    const { role, settings } = aiClaimIntake(this, stage);
    new CfnRule(this, "SeparateIntakeTlsKey", {
      assertions: [settings.FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN,
        settings.FOODTECH_AI_CLAIM_PSEUDONYM_KEY_ARN].map(claimKey => ({
        assert: Fn.conditionNot(Fn.conditionEquals(key, claimKey)),
        assertDescription: "The TLS key must differ from the Claim Check application keys",
      })),
    });

    const execution = new iam.Role(this, "ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      } }),
    });
    const regional = { "aws:RequestedRegion": region };
    const allow = (actions: string[], resource: string, conditions: Record<string, string> = regional) =>
      execution.addToPolicy(new iam.PolicyStatement({
        actions, resources: [resource], conditions: { StringEquals: conditions },
      }));
    const logGroupName = "/foodtech/dev/aiclaimintake";
    const group = new logs.LogGroup(this, "Logs", {
      logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    allow(["ecr:GetAuthorizationToken"], "*");
    allow(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/foodtech/ai-gateway`);
    allow(["logs:CreateLogStream", "logs:PutLogEvents"],
      `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:app/App/*`);
    allow(["secretsmanager:GetSecretValue"], secret);
    allow(["kms:Decrypt"], key, {
      ...regional,
      "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
      "kms:EncryptionContext:SecretARN": secret,
    });

    const tlsDirectory = "/run/foodtech-tls";
    const variables = { ...settings, TMPDIR: tlsDirectory, PYTHONDONTWRITEBYTECODE: "1" };
    const tlsFields = {
      FOODTECH_TLS_SERVER_CERT_PEM: "server_cert_pem",
      FOODTECH_TLS_SERVER_KEY_PEM: "server_key_pem",
      FOODTECH_TLS_BUSINESS_CA_PEM: "business_ca_pem",
    };
    const task = new ecs.CfnTaskDefinition(this, "IntakeTask", {
      family: "foodtech-ai-claim-intake-dev", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      cpu: "512", memory: "1024", taskRoleArn: role.roleArn, executionRoleArn: execution.roleArn,
      volumes: [{ name: "tls" }],
      containerDefinitions: [{
        name: "App", image, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        mountPoints: [{ sourceVolume: "tls", containerPath: tlsDirectory, readOnly: false }],
        portMappings: [{ containerPort: 8443, protocol: "tcp" }],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        secrets: Object.entries(tlsFields).map(([name, field]) => ({
          name, valueFrom: Fn.join("", [secret, `:${field}::`, version]),
        })),
        healthCheck: {
          command: ["CMD", "python", "-c",
            'import socket; socket.create_connection(("127.0.0.1", 8443), timeout=3).close()'],
          interval: 15, timeout: 5, retries: 3, startPeriod: 45,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
        } },
      }],
    });
    task.node.addDependency(role.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    task.addMetadata("com.aws.cloudformation.Context", {
      why: "Register the private intake independently from credential registration and the general Gateway",
      must: ["Immutable Gateway image and TLS version", "Intake-only role without credential decryption",
        "Disposable TLS volume", "Attach only to the reviewed private intake network"],
    });
    this.templateOptions.description = "Standalone private AI Claim Check intake task pinned to a reviewed Gateway image and TLS bundle";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    new CfnOutput(this, "AiClaimIntakeTaskArn", { value: task.ref });
  }
}
