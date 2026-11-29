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
    const taskPrincipal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const executionRole = new iam.Role(this, "ExecutionRole", { assumedBy: taskPrincipal() });
    const workerRole = new iam.Role(this, "WorkerTaskRole", {
      roleName: "foodtech-ai-claim-worker-task-dev", assumedBy: taskPrincipal(),
    });
    const regional = { StringEquals: { "aws:RequestedRegion": region } };
    const addWorkerPolicy = (actions: string[], resource: string, conditions: Record<string, unknown>) => {
      workerRole.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
    };

    addWorkerPolicy(["sqs:ReceiveMessage", "sqs:DeleteMessage"],
      `arn:aws:sqs:${region}:${account}:foodtech-ai-claims-dev`, regional);
    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/foodtech-${name}-dev`;
    const addressed = (
      leading: string[], options: { transactional?: boolean; writes?: boolean; attributes?: string[] } = {},
    ) => ({
      StringEquals: { "aws:RequestedRegion": region },
      ...(options.transactional
        ? { "ForAnyValue:StringEquals": { "dynamodb:EnclosingOperation": ["TransactWriteItems"] } }
        : {}),
      ...(options.writes ? { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } } : {}),
      "ForAllValues:StringLike": { "dynamodb:LeadingKeys": leading },
      ...(options.attributes ? { "ForAllValues:StringEquals": { "dynamodb:Attributes": options.attributes } } : {}),
      Null: {
        "dynamodb:LeadingKeys": "false",
        ...(options.attributes ? { "dynamodb:Attributes": "false" } : {}),
      },
    });
    addWorkerPolicy(["dynamodb:GetItem"], table("ai-claims"), addressed(["CLAIM#*"]));
    addWorkerPolicy(["dynamodb:DeleteItem"], table("ai-claims"), addressed(["CLAIM#*"], { writes: true }));
    addWorkerPolicy(["dynamodb:GetItem"], table("ai-credential-vault"), addressed(["CREDENTIAL#*"]));
    addWorkerPolicy(["dynamodb:ConditionCheckItem"], table("auth-sessions"), addressed(["USER#*"], {
      writes: true, attributes: ["pk", "epoch", "suspended", "deletion_lock_request"],
    }));

    const registry = table("ai-execution-registry");
    const limits = ["LIMIT#????-??#TENANT#*", "LIMIT#????-??#PROJECT#GLOBAL",
      ...["openai", "anthropic", "google"].map(provider => `LIMIT#????-??#PROVIDER#${provider}`)];
    const versioned = ["MODEL#*", "CREDENTIAL#*", "CONSENT#*"];
    addWorkerPolicy(["dynamodb:GetItem"], registry, addressed([
      "EXEC#*", ...versioned, ...limits, "LIMIT#????-??#PROVIDER#ollama",
    ]));
    const transaction = { transactional: true, writes: true };
    addWorkerPolicy(["dynamodb:ConditionCheckItem"], registry, addressed(versioned, { writes: true }));
    addWorkerPolicy(["dynamodb:UpdateItem"], registry, addressed(["EXEC#*"], { ...transaction,
      attributes: ["pk", "sk", "state", "version", "tenant_id", "claim_reference", "claim_auth_epoch",
        "reserved_provider", "external_dispatch_protocol", "external_dispatch_period", "external_dispatch_authorized",
        "actual_cost_usd", "settlement_status", "unreconciled_usd", "result_suppressed"],
    }));
    addWorkerPolicy(["dynamodb:UpdateItem"], registry, addressed(limits, { ...transaction,
      attributes: ["pk", "sk", "version", "remaining_usd", "calls_remaining"],
    }));
    addWorkerPolicy(["dynamodb:UpdateItem"], registry, addressed(["EXEC#*"], { ...transaction,
      attributes: ["pk", "sk", "state", "model_id", "provider", "actual_cost_usd", "settlement_status",
        "unreconciled_usd", "completed_at", "expires", "response_text", "error_code"],
    }));
    addWorkerPolicy(["dynamodb:UpdateItem"], registry, addressed(["ACTIVE#*"], { ...transaction,
      attributes: ["pk", "sk", "reservation_marker", "external_dispatch_authorized"],
    }));
    addWorkerPolicy(["dynamodb:DeleteItem"], registry, addressed(["ACTIVE#*"], { ...transaction,
      attributes: ["pk", "sk", "external_dispatch_authorized"],
    }));

    for (const [arn, purpose] of [[envelopeKey, "AI_CLAIM_CHECK"], [vaultKey, "EXTERNAL_AI_CREDENTIAL"]]) {
      addWorkerPolicy(["kms:Decrypt"], arn, { StringEquals: {
        "aws:RequestedRegion": region,
        "kms:EncryptionContext:purpose": purpose,
        "kms:EncryptionContext:environment": stage,
        "kms:EncryptionContext:schema_version": "1",
      } });
    }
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
      taskRoleArn: workerRole.roleArn,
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
    task.node.addDependency(executionRole.node.findChild("DefaultPolicy"), workerRole.node.findChild("DefaultPolicy"));
    new CfnOutput(this, "ClaimWorkerTaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "ClaimWorkerTaskRoleArn", { value: workerRole.roleArn });
  }
}
