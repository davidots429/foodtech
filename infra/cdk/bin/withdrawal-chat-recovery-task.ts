import { CfnOutput, CfnParameter, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

const roleName = "foodtech-withdrawal-chat-recovery-task-dev";
const taskFamily = "foodtech-withdrawal-chat-recovery-dev";
const repository = "foodtech/ai-gateway";
const logGroupName = "/foodtech/dev/withdrawal-chat-recovery";

export class WithdrawalChatRecoveryTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^[0-9]{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Withdrawal chat recovery requires dev and an explicit regional account");
    }

    const image = this.node.tryGetContext("withdrawalChatRecoveryImage");
    const imagePattern = new RegExp(
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repository}@sha256:[a-f0-9]{64}$`);
    if (typeof image !== "string" || !imagePattern.test(image)) {
      throw new Error("withdrawalChatRecoveryImage must be the reviewed immutable Gateway image");
    }

    const target = (name: string, allowedPattern: string, description: string) => new CfnParameter(this, name,
      { type: "String", noEcho: true, allowedPattern, description }).valueAsString;
    const subject = target("TargetSubject", "^[A-Za-z0-9_-]{1,128}$", "One reviewed recovery subject for the IAM scope");
    const execution = target("TargetExecutionId", "^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$",
      "One reviewed customer chat execution for the IAM scope");
    const key = (name: string) => new CfnParameter(this, name, { type: "String",
      allowedPattern: `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
      description: "Reviewed existing regional DynamoDB storage key" }).valueAsString;
    const managedStorageKey = key("ManagedTableStorageKeyArn");
    const deletionStorageKey = key("DeletionRegistryStorageKeyArn");
    const authTable = "foodtech-auth-sessions-dev";
    const registryTable = "foodtech-ai-execution-registry-dev";
    const deletionTable = "foodtech-deletion-registry-dev";
    const tableArn = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/${name}`;
    const regional = { "aws:RequestedRegion": region };
    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const worker = new iam.Role(this, "RecoveryRole", { roleName, assumedBy: trust() });

    const grant = (action: string, resource: string, conditions: Record<string, unknown>) =>
      worker.addToPolicy(new iam.PolicyStatement({ actions: [action], resources: [resource], conditions }));
    const keysAndFields = (partitionKey: string, attributes: string[]) => ({
      "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [partitionKey], "dynamodb:Attributes": attributes },
      Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
    });
    const active = Fn.join("", ["CHATACTIVE#", subject]);
    const run = Fn.join("", ["CHATEXEC#", execution]);
    const user = Fn.join("", ["USER#", subject]);
    const markerFields = ["pk", "sk", "chat_execution_id", "chat_auth_epoch", "chat_recover_after"];
    const runFields = ["pk", "sk", "state", "version", "reserved_provider", "tenant_id", "chat_auth_epoch",
      "feature", "model_id", "estimated_cost_usd", "credential_id", "external_dispatch_protocol"];
    for (const [leading, fields] of [[active, markerFields], [run, runFields]] as const) {
      grant("dynamodb:GetItem", tableArn(registryTable), {
        StringEquals: { ...regional, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
        ...keysAndFields(leading, fields),
      });
    }
    const mutation = { ...regional, "dynamodb:EnclosingOperation": "TransactWriteItems", "dynamodb:ReturnValues": "NONE" };
    grant("dynamodb:UpdateItem", tableArn(registryTable), {
      StringEquals: mutation,
      ...keysAndFields(run, [...runFields, "actual_cost_usd", "settlement_status", "result_suppressed"]),
    });
    grant("dynamodb:DeleteItem", tableArn(registryTable), {
      StringEquals: mutation, ...keysAndFields(active, markerFields),
    });
    for (const [table, leading, fields] of [
      [authTable, user, ["pk", "suspended", "deletion_lock_request", "epoch", "withdrawal_request_id", "withdrawal_status"]],
      [deletionTable, "REGISTRY", ["pk", "sk", "status", "request_id", "reconciliation_hold_until"]],
    ] as const) {
      grant("dynamodb:ConditionCheckItem", tableArn(table), {
        StringEquals: { ...regional, "dynamodb:ReturnValues": "NONE" },
        ...keysAndFields(leading, [...fields]),
      });
    }
    for (const [resource, names] of [[managedStorageKey, [authTable, registryTable]], [deletionStorageKey, [deletionTable]]] as const) {
      grant("kms:Decrypt", resource, { StringEquals: { ...regional, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
        "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
        "kms:EncryptionContext:aws:dynamodb:tableName": [...names] } });
    }
    grant("sts:GetCallerIdentity", "*", { StringEquals: regional });

    const group = new logs.LogGroup(this, "Logs", {
      logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const executionRole = new iam.Role(this, "ExecutionRole", { assumedBy: trust() });
    for (const [actions, resource] of [
      [["ecr:GetAuthorizationToken"], "*"],
      [["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
        `arn:aws:ecr:${region}:${account}:repository/${repository}`],
      [["logs:CreateLogStream", "logs:PutLogEvents"],
        `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:worker/recovery/*`],
    ] as const) {
      executionRole.addToPolicy(new iam.PolicyStatement({ actions: [...actions], resources: [resource],
        conditions: { StringEquals: regional } }));
    }

    const task = new ecs.CfnTaskDefinition(this, "RecoveryTask", {
      family: taskFamily, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: worker.roleArn, executionRoleArn: executionRole.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{
        name: "recovery", image, essential: true, user: "10001:10001", readonlyRootFilesystem: true,
        privileged: false, stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_ai_gateway.withdrawal_chat_recovery"],
        environment: [
          { name: "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ENABLED", value: "false" },
          { name: "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_ROLE_ARN", value: worker.roleArn },
          { name: "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_MAX_SECONDS", value: "60" },
          { name: "PYTHONDONTWRITEBYTECODE", value: "1" },
        ],
        logConfiguration: { logDriver: "awslogs", options: { "awslogs-group": group.logGroupName,
          "awslogs-region": region, "awslogs-stream-prefix": "worker" } },
      }],
    });
    task.node.addDependency(worker.node.findChild("DefaultPolicy"), executionRole.node.findChild("DefaultPolicy"));
    task.addMetadata("com.aws.cloudformation.Context", {
      why: "Register one bounded, manually launched withdrawal chat recovery command",
      must: ["Use an exact reviewed image that reads and writes CHATEXEC and CHATACTIVE partitions",
        "Review the exact synthetic execution, owner, request and locked epoch before each manual launch",
        "Keep the task disabled in its definition and verify ambiguous results before retry"],
    });
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    this.templateOptions.description = "Manual exact-target withdrawal recovery for one expired customer chat reservation";
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
  }
}
