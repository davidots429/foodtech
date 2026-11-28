import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

export class AiClaimWorkerTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim worker requires dev and an explicit regional account");
    }

    const parameter = (name: string, allowedPattern: string) => new CfnParameter(this, name, {
      type: "String", allowedPattern,
    }).valueAsString;
    const image = parameter("WorkerImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/foodtech/ai-gateway@sha256:[a-f0-9]{64}$`);
    const workerRoleArn = parameter("WorkerTaskRoleArn", `^arn:aws:iam::${account}:role/foodtech-ai-claim-worker-task-dev$`);
    const key = (name: string) => parameter(name,
      `^arn:aws:kms:${region}:${account}:key/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`);
    const envelopeKey = key("ClaimEnvelopeKeyArn");
    const vaultKey = key("CredentialVaultKeyArn");
    new CfnRule(this, "DistinctApplicationKeys", { assertions: [{
      assert: Fn.conditionNot(Fn.conditionEquals(envelopeKey, vaultKey)),
      assertDescription: "The Claim Check envelope key must differ from the credential Vault key",
    }] });

    const group = new logs.LogGroup(this, "Logs", {
      logGroupName: "/foodtech/dev/ai-claim-worker",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const executionRole = new iam.Role(this, "ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      } }),
    });
    const regional = { StringEquals: { "aws:RequestedRegion": region } };
    executionRole.addToPolicy(new iam.PolicyStatement({
      actions: ["ecr:GetAuthorizationToken"], resources: ["*"], conditions: regional,
    }));
    executionRole.addToPolicy(new iam.PolicyStatement({
      actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      resources: [`arn:aws:ecr:${region}:${account}:repository/foodtech/ai-gateway`], conditions: regional,
    }));
    executionRole.addToPolicy(new iam.PolicyStatement({
      actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
      resources: [`arn:aws:logs:${region}:${account}:log-group:${group.logGroupName}:log-stream:worker/claim/*`],
      conditions: regional,
    }));

    const settings = {
      AWS_DEFAULT_REGION: region,
      FOODTECH_STAGE: stage,
      FOODTECH_SERVICE: "ai-claim-worker",
      FOODTECH_EXTERNAL_EXECUTION_ENABLED: "true",
      FOODTECH_AI_CLAIM_WORKER_ENABLED: "true",
      FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
      FOODTECH_AI_REGISTRY_TABLE: "foodtech-ai-execution-registry-dev",
      FOODTECH_AUTH_TABLE: "foodtech-auth-sessions-dev",
      FOODTECH_CREDENTIAL_VAULT_TABLE: "foodtech-ai-credential-vault-dev",
      FOODTECH_CREDENTIAL_KMS_KEY_ARNS: vaultKey,
      FOODTECH_AI_CLAIM_TABLE: "foodtech-ai-claims-dev",
      FOODTECH_AI_CLAIM_QUEUE_URL: `https://sqs.${region}.amazonaws.com/${account}/foodtech-ai-claims-dev`,
      FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN: envelopeKey,
    };
    const task = new ecs.CfnTaskDefinition(this, "ClaimWorkerTask", {
      family: "foodtech-ai-claim-worker-dev",
      requiresCompatibilities: ["FARGATE"],
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      networkMode: "awsvpc",
      cpu: "256",
      memory: "512",
      taskRoleArn: workerRoleArn,
      executionRoleArn: executionRole.roleArn,
      containerDefinitions: [{
        name: "claim", image, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        environment: Object.entries(settings).map(([name, value]) => ({ name, value })),
        logConfiguration: {
          logDriver: "awslogs",
          options: {
            "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "worker",
          },
        },
      }],
    });
    task.node.addDependency(executionRole.node.findChild("DefaultPolicy"));
    new CfnOutput(this, "ClaimWorkerTaskDefinitionArn", { value: task.ref });
  }
}
