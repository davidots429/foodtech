import { CfnOutput, CfnParameter, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

export class WithdrawalReservationTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^[0-9]{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("withdrawal reservation recovery requires dev and an explicit regional account");
    }
    const image = this.node.tryGetContext("withdrawalReservationImage");
    const imagePattern = new RegExp(`^${account}\\.dkr\\.ecr\\.${region}\\.amazonaws\\.com/foodtech/ai-gateway@sha256:[a-f0-9]{64}$`);
    if (typeof image !== "string" || !imagePattern.test(image)) {
      throw new Error("withdrawalReservationImage must be the reviewed immutable Gateway image");
    }
    const scopeParam = (name: string, allowedPattern: string) => new CfnParameter(this, name,
      { type: "String", noEcho: true, allowedPattern }).valueAsString;
    const subject = scopeParam("TargetSubject", "^[A-Za-z0-9_-]{1,128}$");
    const execution = scopeParam("TargetExecutionId", "^[A-Za-z0-9_-]{1,128}$");
    const request = scopeParam("TargetRequestId", "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$");
    const period = scopeParam("TargetAccountingPeriod", "^[0-9]{4}-(0[1-9]|1[0-2])$");
    const provider = new CfnParameter(this, "TargetProvider", { type: "String",
      allowedValues: ["openai", "anthropic", "google"] }).valueAsString;
    const key = (name: string) => new CfnParameter(this, name, { type: "String",
      allowedPattern: `^arn:aws:kms:${region}:${account}:key/[a-f0-9-]{36}$` }).valueAsString;
    const managedStorageKey = key("ManagedTableStorageKeyArn");
    const deletionRegistryStorageKey = key("DeletionRegistryStorageKeyArn");

    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/foodtech-${name}-dev`;
    const auth = table("auth-sessions"), registry = table("deletion-registry"), ai = table("ai-execution-registry");
    const reservation = Fn.join("", ["EXEC#", execution]);
    const active = Fn.join("", ["ACTIVE#", subject]);
    const authKey = Fn.join("", ["USER#", subject]);
    const limits = [Fn.join("", ["LIMIT#", period, "#TENANT#", subject]),
      Fn.join("", ["LIMIT#", period, "#PROVIDER#", provider]), Fn.join("", ["LIMIT#", period, "#PROJECT#GLOBAL"])];
    const regional = { "aws:RequestedRegion": region };
    const principal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const worker = new iam.Role(this, "RecoveryRole", {
      roleName: "foodtech-external-dispatch-recovery-task-dev", assumedBy: principal(),
    });
    const keys = (leading: string[], attributes?: string[]) => ({
      "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": leading,
        ...(attributes ? { "dynamodb:Attributes": attributes } : {}) },
      Null: { "dynamodb:LeadingKeys": "false", ...(attributes ? { "dynamodb:Attributes": "false" } : {}) },
    });
    const grant = (actions: string[], resource: string, conditions: Record<string, unknown>) =>
      worker.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
    for (const [resource, leading, fields] of [
      [auth, authKey, ["pk", "suspended", "deletion_lock_request"]],
      [registry, "REGISTRY", ["pk", "sk", "status", "request_id", "reconciliation_hold_until"]],
    ] as const) {
      grant(["dynamodb:GetItem"], resource, { StringEquals: { ...regional,
        "dynamodb:EnclosingOperation": "TransactGetItems", "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
        ...keys([leading], [...fields]) });
      grant(["dynamodb:ConditionCheckItem"], resource, { StringEquals: { ...regional, "dynamodb:ReturnValues": "NONE" },
        ...keys([leading], [...fields]) });
    }
    grant(["dynamodb:GetItem"], ai, { StringEquals: { ...regional, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
      ...keys([active], ["pk", "sk"]) });
    grant(["dynamodb:GetItem"], ai, { StringEquals: regional, ...keys([reservation, ...limits]) });
    const transaction = { ...regional, "dynamodb:EnclosingOperation": "TransactWriteItems", "dynamodb:ReturnValues": "NONE" };
    grant(["dynamodb:UpdateItem"], ai, { StringEquals: transaction, ...keys([reservation],
      ["pk", "sk", "state", "version", "actual_cost_usd", "settlement_status", "unreconciled_usd", "result_suppressed",
        "external_dispatch_protocol", "external_dispatch_period", "external_dispatch_authorized"]) });
    grant(["dynamodb:UpdateItem"], ai, { StringEquals: transaction,
      ...keys(limits, ["pk", "sk", "version", "remaining_usd"]) });
    grant(["dynamodb:DeleteItem"], ai, { StringEquals: transaction, ...keys([active], ["pk", "sk", "external_dispatch_authorized"]) });
    for (const [resource, names] of [[managedStorageKey, ["auth-sessions", "ai-execution-registry"]],
      [deletionRegistryStorageKey, ["deletion-registry"]]] as const) {
      grant(["kms:Decrypt"], resource, { StringEquals: { ...regional, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
        "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
        "kms:EncryptionContext:aws:dynamodb:tableName": names.map(name => `foodtech-${name}-dev`) } });
    }
    grant(["sts:GetCallerIdentity"], "*", { StringEquals: regional });

    const group = new logs.LogGroup(this, "Logs", { logGroupName: "/foodtech/dev/external-dispatch-recovery",
      retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN });
    const runRole = new iam.Role(this, "ExecutionRole", { assumedBy: principal() });
    for (const [actions, resource] of [
      [["ecr:GetAuthorizationToken"], "*"],
      [["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
        `arn:aws:ecr:${region}:${account}:repository/foodtech/ai-gateway`],
      [["logs:CreateLogStream", "logs:PutLogEvents"], `arn:aws:logs:${region}:${account}:log-group:${group.logGroupName}:log-stream:worker/recovery/*`],
    ] as const) runRole.addToPolicy(new iam.PolicyStatement({ actions: [...actions], resources: [resource],
      conditions: { StringEquals: regional } }));
    const environment = {
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_ENABLED: "true",
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_ROLE_ARN: worker.roleArn,
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_SUBJECT: subject,
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_REQUEST_ID: request,
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_EXECUTION_ID: execution,
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PERIOD: period,
      FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PROVIDER: provider,
    };
    const task = new ecs.CfnTaskDefinition(this, "RecoveryTask", {
      family: "foodtech-external-dispatch-recovery-dev", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: worker.roleArn, executionRoleArn: runRole.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{ name: "recovery", image, essential: true,
        user: "10001:10001", readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_ai_gateway.withdrawal_reservation_worker"],
        environment: Object.entries(environment).map(([name, value]) => ({ name, value })),
        logConfiguration: { logDriver: "awslogs", options: { "awslogs-group": group.logGroupName,
          "awslogs-region": region, "awslogs-stream-prefix": "worker" } } }],
    });
    task.node.addDependency(worker.node.findChild("DefaultPolicy"), runRole.node.findChild("DefaultPolicy"));
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
  }
}
