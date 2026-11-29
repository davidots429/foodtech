import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

const family = "foodtech-withdrawal-expiry-dev";
const repository = "foodtech/maintenance-dev";
const logGroupName = "/foodtech/dev/withdrawal-expiry";
const auth = "foodtech-auth-sessions-dev";
const vault = "foodtech-identity-vault-dev";
const capsule = "foodtech-link-capsule-dev";
const registry = "foodtech-deletion-registry-dev";
const prefix = "FOODTECH_WITHDRAWAL_EXPIRY_";

export class WithdrawalExpiryTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || account !== "573693340100" || region !== "ap-southeast-2") {
      throw new Error("Withdrawal expiry trial requires the Foodtech Sydney development account");
    }

    const uuidPattern = "^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$";
    const param = (name: string, allowedPattern: string, description: string, noEcho = false) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description, noEcho }).valueAsString;
    const subject = param("SyntheticSubject", uuidPattern, "Reserved synthetic owner UUID", true);
    const request = param("SyntheticRequestId", uuidPattern, "Reserved synthetic request and registry partition UUID", true);
    const vaultId = param("SyntheticVaultId", uuidPattern, "Reserved synthetic Vault UUID", true);
    const locator = param("SyntheticCapsuleLocator", "^[A-Za-z0-9_-]{43}$", "Reserved synthetic Capsule locator", true);
    const image = param("ImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repository}@sha256:[a-f0-9]{64}$`,
      "Reviewed maintenance image containing the withdrawal expiry worker");
    const key = (name: string, description: string) => param(name,
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$`, description);
    const locatorKey = key("DeletionLocatorKeyArn", "Existing deletion locator envelope key, independent of DynamoDB SSE");
    const storage = [
      [key("IdentityVaultStorageKeyArn", "Existing Identity Vault table encryption key"), vault],
      [key("LinkCapsuleStorageKeyArn", "Existing Capsule table encryption key"), capsule],
      [key("DeletionRegistryStorageKeyArn", "Existing deletion registry table encryption key"), registry],
    ] as const;
    new CfnRule(this, "LocatorKeyIsSeparateFromStorage", {
      assertions: storage.map(([storageKey]) => ({
        assert: Fn.conditionNot(Fn.conditionEquals(locatorKey, storageKey)),
        assertDescription: "The deletion locator key must differ from every table encryption key",
      })),
    });

    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const worker = new iam.Role(this, "WorkerRole", {
      roleName: "foodtech-withdrawal-expiry-task-dev", assumedBy: trust(),
    });
    const regional = { "aws:RequestedRegion": region };
    const grant = (action: string, resource: string, conditions: Record<string, object>) =>
      worker.addToPolicy(new iam.PolicyStatement({ actions: [action], resources: [resource], conditions }));
    const tableArn = (table: string) => `arn:aws:dynamodb:${region}:${account}:table/${table}`;
    const user = Fn.join("", ["USER#", subject]);
    const trialPartition = Fn.join("", ["SYNTHETIC_WITHDRAWAL#", request]);
    const keyScope = (keyValue: string) => ({ "dynamodb:LeadingKeys": [keyValue] });
    for (const [table, keyValue] of [[auth, user], [vault, vaultId], [capsule, locator]]) {
      grant("dynamodb:GetItem", tableArn(table), {
        StringEquals: regional,
        "ForAllValues:StringEquals": keyScope(keyValue),
        Null: { "dynamodb:LeadingKeys": "false" },
      });
    }

    const update = (table: string, keyValue: string, attributes: string[], transactional: boolean) =>
      grant("dynamodb:UpdateItem", tableArn(table), {
        StringEquals: { ...regional, ...(transactional ? { "dynamodb:EnclosingOperation": "TransactWriteItems" } : {}) },
        "ForAllValues:StringEquals": { ...keyScope(keyValue), "dynamodb:Attributes": attributes },
        Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false",
          ...(!transactional ? { "dynamodb:EnclosingOperation": "true" } : {}) },
        StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
      });
    const observedWithdrawal = ["pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id",
      "withdrawal_requested_at", "withdrawal_deadline", "deletion_lock_request", "vault_id", "withdrawal_expiry_trial_id"];
    update(auth, user, [...observedWithdrawal, "withdrawal_epoch"], false);
    update(auth, user, observedWithdrawal, true);
    update(vault, vaultId, ["pk", "sk", "state", "revision", "capsule_locator", "deletion_request_id"], true);
    update(capsule, locator, ["pk", "sk", "state", "revision", "deletion_request_id"], true);
    // LeadingKeys constrains the whole synthetic partition. A sort key or an
    // attribute list cannot safely scope PutItem inside the real REGISTRY partition.
    grant("dynamodb:PutItem", tableArn(registry), {
      StringEquals: { ...regional, "dynamodb:EnclosingOperation": "TransactWriteItems" },
      "ForAllValues:StringEquals": keyScope(trialPartition),
      Null: { "dynamodb:LeadingKeys": "false" },
      StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
    });
    grant("kms:GenerateDataKey", locatorKey, { StringEquals: {
      ...regional,
      "kms:EncryptionContext:purpose": "DELETION_REGISTRY",
      "kms:EncryptionContext:environment": stage,
      "kms:EncryptionContext:schema_version": "1",
      "kms:EncryptionContext:request_id": request,
      "kms:EncryptionContext:field": ["internal_user_id", "capsule_locator"],
    } });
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
        `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:worker/expiry/*`],
    ] as const) {
      execution.addToPolicy(new iam.PolicyStatement({ actions: [...actions], resources: [resource],
        conditions: { StringEquals: regional } }));
    }
    const task = new ecs.CfnTaskDefinition(this, "ExpiryTask", {
      family, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: worker.roleArn, executionRoleArn: execution.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{
        name: "expiry", image, essential: true, user: "10001:10001", readonlyRootFilesystem: true,
        privileged: false, stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_business_api.withdrawal_expiry_worker"],
        environment: [
          { name: "FOODTECH_STAGE", value: stage },
          { name: "AWS_REGION", value: region },
          { name: "PYTHONDONTWRITEBYTECODE", value: "1" },
          ...Object.entries({
            ENABLED: "false", ROLE_ARN: worker.roleArn,
            ROLE_ID: (worker.node.defaultChild as iam.CfnRole).attrRoleId,
            SUBJECT: subject, REQUEST_ID: request, VAULT_ID: vaultId,
            CAPSULE_LOCATOR: locator, LOCATOR_KEY_ARN: locatorKey,
          }).map(([name, value]) => ({ name: prefix + name, value })),
        ],
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "worker",
        } },
      }],
    });
    task.node.addDependency(worker.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    task.addMetadata("com.aws.cloudformation.Context", {
      why: "Prepare one manual synthetic expiry-to-lock transaction in the existing development tables",
      must: ["Use only the reserved synthetic subject, request, Vault and Capsule",
        "Use a reviewed private network with regional STS, DynamoDB, KMS, ECR and logs access",
        "Require separate approval for enabling and running the task"],
    });
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
    this.templateOptions.description = "Disabled exact-target synthetic withdrawal expiry task and scoped roles";
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "WorkerRoleArn", { value: worker.roleArn });
  }
}
