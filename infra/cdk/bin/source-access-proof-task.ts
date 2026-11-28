import { CfnOutput, CfnParameter, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

export class SourceAccessProofTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^[0-9]{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("source access proof requires dev and an explicit regional account");
    }
    const image = this.node.tryGetContext("sourceAccessProofImage");
    const imagePattern = new RegExp(`^${account}\\.dkr\\.ecr\\.${region}\\.amazonaws\\.com/foodtech/maintenance-dev@sha256:[a-f0-9]{64}$`);
    if (typeof image !== "string" || !imagePattern.test(image)) {
      throw new Error("sourceAccessProofImage must be the reviewed immutable maintenance image");
    }
    const subject = new CfnParameter(this, "TargetSubject", { type: "String", noEcho: true, allowedPattern: "^[A-Za-z0-9_-]{1,128}$" });
    const request = new CfnParameter(this, "TargetRequestId", { type: "String", noEcho: true,
      allowedPattern: "^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$" });
    const epoch = new CfnParameter(this, "TargetAuthEpoch", { type: "String", noEcho: true, allowedPattern: "^[1-9][0-9]{0,18}$" });
    const key = (id: string) => new CfnParameter(this, id, { type: "String",
      allowedPattern: `^arn:aws:kms:${region}:${account}:key/[a-f0-9-]{36}$` }).valueAsString;
    const registryKey = key("RegistryStorageKeyArn"), progressKey = key("ProgressStorageKeyArn");
    const checkpointKey = key("ProgressCheckpointKeyArn"), managedKey = key("DynamoDbManagedKeyArn");
    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/foodtech-${name}-dev`;
    const auth = table("auth-sessions"), registry = table("deletion-registry");
    const catalog = table("source-access"), progress = table("deletion-progress");
    const requestKey = Fn.join("", ["REQ#", request.valueAsString]);
    const fenceKey = Fn.join("", ["DELETION_ATTESTATION#WRITER_FENCE#", request.valueAsString]);
    const proofKey = Fn.join("", ["DELETION_ATTESTATION#SOURCE_ACCESS#", request.valueAsString]);
    const subjectKey = Fn.join("", ["USER#", subject.valueAsString]);
    const regional = { "aws:RequestedRegion": region };
    const principal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const taskRole = new iam.Role(this, "ProofRole", {
      roleName: "foodtech-source-access-proof-task-dev", assumedBy: principal(),
    });
    const keys = (patterns: string[], attributes?: string[], patternMatch = false) => ({
      "ForAllValues:StringEquals": {
        ...(patternMatch ? {} : { "dynamodb:LeadingKeys": patterns }),
        ...(attributes ? { "dynamodb:Attributes": attributes } : {}),
      },
      ...(patternMatch ? { "ForAllValues:StringLike": { "dynamodb:LeadingKeys": patterns } } : {}),
      Null: { "dynamodb:LeadingKeys": "false", ...(attributes ? { "dynamodb:Attributes": "false" } : {}) },
    });
    const projectedRead = (tableArn: string, partitions: string[], attributes: string[], patternMatch = false,
      transactionOnly = true) =>
      taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["dynamodb:GetItem"], resources: [tableArn], conditions: {
        StringEquals: { ...regional, "dynamodb:Select": "SPECIFIC_ATTRIBUTES",
          ...(transactionOnly ? { "dynamodb:EnclosingOperation": "TransactGetItems" } : {}) },
        ...keys(partitions, attributes, patternMatch),
      } }));
    projectedRead(auth, [subjectKey], ["pk", "epoch", "suspended", "deletion_lock_request", "withdrawal_request_id",
      "withdrawal_status", "withdrawal_requested_at", "withdrawal_deadline", "withdrawal_epoch", "source_read_grants"]);
    projectedRead(registry, ["REGISTRY"], ["pk", "sk", "request_id", "status", "version", "policy_version", "reconciliation_hold_until"]);
    projectedRead(catalog, ["GRANT#*"], ["pk", "sk", "grant_id", "source_partition", "permission", "schema", "version"], true);
    const checkpointAttrs = ["pk", "sk", "state", "version", "encrypted_checkpoint"];
    const proofAttrs = ["pk", "sk", "state", "registry_version", "policy_version", "residual_count",
      "writer_fence_digest", "verification_digest"];
    projectedRead(progress, [requestKey, fenceKey], [...new Set([...checkpointAttrs, ...proofAttrs])], false, false);
    taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["dynamodb:GetItem"], resources: [progress],
      conditions: { StringEquals: regional, ...keys([proofKey]) } }));
    for (const [tableArn, partitions] of [[auth, [subjectKey]], [registry, ["REGISTRY"]], [progress, [requestKey, fenceKey]]] as const) {
      taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["dynamodb:ConditionCheckItem"], resources: [tableArn],
        conditions: { StringEquals: { ...regional, "dynamodb:ReturnValues": "NONE" }, ...keys([...partitions]) } }));
    }
    for (const [action, partition, attributes] of [
      ["dynamodb:UpdateItem", requestKey, checkpointAttrs],
      ["dynamodb:PutItem", proofKey, proofAttrs],
    ] as const) taskRole.addToPolicy(new iam.PolicyStatement({ actions: [action], resources: [progress], conditions: {
      StringEquals: { ...regional, "dynamodb:EnclosingOperation": "TransactWriteItems", "dynamodb:ReturnValues": "NONE" },
      ...keys([partition], attributes),
    } }));
    for (const [keyArn, names] of [[registryKey, ["deletion-registry"]], [progressKey, ["deletion-progress"]],
      [managedKey, ["auth-sessions", "source-access"]]] as const) {
      taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["kms:Decrypt"], resources: [keyArn], conditions: {
        StringEquals: { ...regional, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
          "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
          "kms:EncryptionContext:aws:dynamodb:tableName": names.map(name => `foodtech-${name}-dev`) },
      } }));
    }
    taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["kms:GenerateDataKey", "kms:Decrypt"], resources: [checkpointKey],
      conditions: { StringEquals: { ...regional, "kms:EncryptionContext:purpose": "DELETION_PROGRESS_CHECKPOINT",
        "kms:EncryptionContext:schema_version": "1", "kms:EncryptionContext:environment": "dev",
        "kms:EncryptionContext:source_table": catalog, "kms:EncryptionContext:request_id": request.valueAsString,
        "kms:EncryptionContext:version": "1", "kms:EncryptionContext:state": "VERIFYING" },
      StringLike: { "kms:EncryptionContext:domain": ["SOURCE_GRANT_INVENTORY", "SOURCE_GRANT_PAGE_*"] } },
    }));
    taskRole.addToPolicy(new iam.PolicyStatement({ actions: ["sts:GetCallerIdentity"], resources: ["*"],
      conditions: { StringEquals: regional } }));

    const group = new logs.LogGroup(this, "Logs", { logGroupName: "/foodtech/dev/source-access-proof",
      retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: principal() });
    execution.addToPolicy(new iam.PolicyStatement({ actions: ["ecr:GetAuthorizationToken"], resources: ["*"],
      conditions: { StringEquals: regional } }));
    execution.addToPolicy(new iam.PolicyStatement({
      actions: ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
      resources: [`arn:aws:ecr:${region}:${account}:repository/foodtech/maintenance-dev`],
      conditions: { StringEquals: regional },
    }));
    execution.addToPolicy(new iam.PolicyStatement({ actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
      resources: [`arn:aws:logs:${region}:${account}:log-group:${group.logGroupName}:log-stream:worker/proof/*`],
      conditions: { StringEquals: regional },
    }));
    const variables = {
      FOODTECH_SOURCE_ACCESS_PROOF_ENABLED: "true", FOODTECH_SOURCE_ACCESS_PROOF_ROLE_ARN: taskRole.roleArn,
      FOODTECH_SOURCE_ACCESS_CHECKPOINT_KEY_ARN: checkpointKey, FOODTECH_SOURCE_ACCESS_PROOF_SUBJECT: subject.valueAsString,
      FOODTECH_SOURCE_ACCESS_PROOF_REQUEST_ID: request.valueAsString, FOODTECH_SOURCE_ACCESS_PROOF_AUTH_EPOCH: epoch.valueAsString,
    };
    const task = new ecs.CfnTaskDefinition(this, "Task", {
      family: "foodtech-source-access-proof-dev", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: taskRole.roleArn, executionRoleArn: execution.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{ name: "proof", image, essential: true,
        user: "10001:10001", readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_business_api.source_access_proof_worker"],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        logConfiguration: { logDriver: "awslogs", options: { "awslogs-group": group.logGroupName,
          "awslogs-region": region, "awslogs-stream-prefix": "worker" } } }],
    });
    task.node.addDependency(taskRole.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
  }
}
