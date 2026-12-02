import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

const family = "foodtech-withdrawal-due-dev";
const repository = "foodtech/maintenance-dev";
const logGroupName = "/foodtech/dev/withdrawal-due";
const auth = "foodtech-auth-sessions-dev";
const vault = "foodtech-identity-vault-dev";
const capsule = "foodtech-link-capsule-dev";
const registry = "foodtech-deletion-registry-dev";
const uuid = "????????-????-????-????-????????????";
const lifecycle = ["pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id",
  "withdrawal_requested_at", "withdrawal_deadline", "deletion_lock_request", "withdrawal_dispatch_state",
  "withdrawal_expiry_trial_id", "synthetic_withdrawal_test"];
const metadata = ["pk", "sk", "state", "revision", "deletion_request_id"];

export class WithdrawalDueTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || account !== "573693340100" || region !== "ap-southeast-2") {
      throw new Error("Withdrawal due task requires the Foodtech Sydney development account");
    }

    const image = new CfnParameter(this, "ImageUri", {
      type: "String",
      allowedPattern: `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repository}@sha256:[a-f0-9]{64}$`,
      description: "Reviewed maintenance image containing the regular withdrawal launcher",
    }).valueAsString;
    const key = (name: string) => new CfnParameter(this, name, {
      type: "String",
      allowedPattern: `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$`,
    }).valueAsString;
    const locatorKey = key("DeletionLocatorKeyArn");
    const storage = [
      [key("IdentityVaultStorageKeyArn"), vault],
      [key("LinkCapsuleStorageKeyArn"), capsule],
      [key("DeletionRegistryStorageKeyArn"), registry],
    ] as const;
    new CfnRule(this, "LocatorKeyIsSeparateFromStorage", {
      assertions: storage.map(([storageKey]) => ({
        assert: Fn.conditionNot(Fn.conditionEquals(locatorKey, storageKey)),
        assertDescription: "The deletion locator key must differ from each table encryption key",
      })),
    });

    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const worker = new iam.Role(this, "WorkerRole", {
      roleName: "foodtech-withdrawal-due-task-dev", assumedBy: trust(),
    });
    const regional = { "aws:RequestedRegion": region };
    const grant = (action: string, resource: string, conditions: Record<string, object>) =>
      worker.addToPolicy(new iam.PolicyStatement({ actions: [action], resources: [resource], conditions }));
    const tableArn = (table: string) => `arn:aws:dynamodb:${region}:${account}:table/${table}`;
    const limitFields = (attributes: string[]) => ({
      "ForAllValues:StringEquals": { "dynamodb:Attributes": attributes },
      Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
    });
    grant("dynamodb:Query", tableArn(auth) + "/index/WithdrawalDue", {
      StringEquals: { ...regional, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
      "ForAllValues:StringEquals": {
        "dynamodb:LeadingKeys": ["PENDING", "DELETING"],
        "dynamodb:Attributes": ["pk", "withdrawal_request_id", "withdrawal_dispatch_state", "withdrawal_deadline"],
      },
      Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
    });
    const user = `USER#${uuid}`;
    const capsuleKey = "?".repeat(43);
    const read = (table: string, leading: string, attributes: string[]) =>
      grant("dynamodb:GetItem", tableArn(table), {
        ...limitFields(attributes),
        StringEquals: { ...regional, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": [leading] },
      });
    read(auth, user, [...lifecycle, "withdrawal_epoch", "vault_id"]);
    read(vault, uuid, [...metadata, "internal_user_id", "capsule_locator"]);
    read(capsule, capsuleKey, metadata);

    const update = (table: string, leading: string, attributes: string[], transactional: boolean) => {
      const fields = limitFields(attributes);
      grant("dynamodb:UpdateItem", tableArn(table), {
        ...fields,
        StringEquals: { ...regional,
          ...(transactional ? { "dynamodb:EnclosingOperation": "TransactWriteItems" } : {}) },
        StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": [leading] },
        Null: { ...fields.Null, ...(!transactional ? { "dynamodb:EnclosingOperation": "true" } : {}) },
      });
    };
    update(auth, user, [...lifecycle, "withdrawal_epoch"], false);
    update(auth, user, [...lifecycle, "vault_id"], true);
    update(vault, uuid, [...metadata, "capsule_locator"], true);
    update(capsule, capsuleKey, metadata, true);
    // IAM scopes this to the partition and fields. The worker enforces the request sort key and transaction invariants.
    update(registry, "REGISTRY", ["pk", "sk", "request_id", "requested_at", "status", "encrypted_user_id",
      "encrypted_capsule_locator", "policy_version", "version"], true);

    grant("kms:GenerateDataKey", locatorKey, {
      StringEquals: { ...regional, "kms:EncryptionContext:purpose": "DELETION_REGISTRY",
        "kms:EncryptionContext:environment": stage, "kms:EncryptionContext:schema_version": "1",
        "kms:EncryptionContext:field": ["internal_user_id", "capsule_locator"] },
      StringLike: { "kms:EncryptionContext:request_id": uuid },
      "ForAllValues:StringEquals": { "kms:EncryptionContextKeys": [
        "purpose", "environment", "schema_version", "request_id", "field", "aws-crypto-public-key",
      ] },
    });
    for (const [storageKey, table] of storage) {
      grant("kms:Decrypt", storageKey, { StringEquals: {
        ...regional, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
        "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
        "kms:EncryptionContext:aws:dynamodb:tableName": table,
      } });
    }

    const group = new logs.LogGroup(this, "Logs", {
      logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: trust() });
    for (const [actions, resource] of [
      [["ecr:GetAuthorizationToken"], "*"],
      [["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
        `arn:aws:ecr:${region}:${account}:repository/${repository}`],
      [["logs:CreateLogStream", "logs:PutLogEvents"],
        `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:worker/due/*`],
    ] as const) {
      execution.addToPolicy(new iam.PolicyStatement({ actions: [...actions], resources: [resource],
        conditions: { StringEquals: regional } }));
    }
    const roleId = (worker.node.defaultChild as iam.CfnRole).attrRoleId;
    const task = new ecs.CfnTaskDefinition(this, "DueTask", {
      family, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: worker.roleArn, executionRoleArn: execution.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{
        name: "due", image, essential: true, user: "10001:10001", readonlyRootFilesystem: true,
        privileged: false, stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_business_api.withdrawal_due_worker"],
        environment: [
          { name: "FOODTECH_STAGE", value: stage },
          { name: "AWS_REGION", value: region },
          { name: "PYTHONDONTWRITEBYTECODE", value: "1" },
          ...Object.entries({ ENABLED: "false", ROLE_ARN: worker.roleArn, ROLE_ID: roleId, LOCATOR_KEY_ARN: locatorKey })
            .map(([name, value]) => ({ name: "FOODTECH_WITHDRAWAL_DUE_" + name, value })),
        ],
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "worker",
        } },
      }],
    });
    task.node.addDependency(worker.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    task.addMetadata("com.aws.cloudformation.Context", {
      why: "Prepare one bounded pass that locks due withdrawals and registers encrypted recovery locators",
      must: ["Enable only after the WithdrawalDue index is active and the pinned image and role are verified",
        "Use a separately reviewed private network and narrowly scoped manual invocation",
        "Keep scheduling and permanent deletion outside this task definition"],
    });
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    this.templateOptions.description = "Disabled manual Fargate task for a bounded regular withdrawal expiry pass";
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "WorkerRoleArn", { value: worker.roleArn });
    new CfnOutput(this, "WorkerRoleId", { value: roleId });
    new CfnOutput(this, "ExecutionRoleArn", { value: execution.roleArn });
  }
}
