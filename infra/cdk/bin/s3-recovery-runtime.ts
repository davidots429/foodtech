import { CfnOutput, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { reviewedS3RecoveryScope } from "./s3-recovery-access.js";

/** Manual definition only; all storage, keys, roles and network are external. */
export class S3RecoveryRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account) || this.region !== "ap-southeast-2") {
      throw new Error("S3 recovery runtime requires dev and an explicit regional account");
    }
    const { source, restored, prefix } = reviewedS3RecoveryScope(this);
    const required = (name: string, pattern: RegExp) => {
      const value = this.node.tryGetContext(name);
      if (typeof value !== "string" || !pattern.test(value)) {
        throw new Error(`${name} requires an exact reviewed value`);
      }
      return value;
    };
    const image = required("s3RecoveryImageUri", new RegExp(
      `^${this.account}\\.dkr\\.ecr\\.${this.region.replaceAll(".", "\\.")}\\.amazonaws\\.com/foodtech/maintenance-dev@sha256:[a-f0-9]{64}$`,
    ));
    const attempt = required("s3RecoveryAttemptId", /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/);
    const restoreAt = required("s3RecoveryRestoreAt", /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/);
    const parsed = new Date(restoreAt);
    if (!Number.isFinite(parsed.getTime()) || parsed.toISOString() !== restoreAt.replace("Z", ".000Z")) {
      throw new Error("s3RecoveryRestoreAt requires a valid UTC date");
    }
    const digest = required("s3RecoveryPlanDigest", /^[a-f0-9]{64}$/);
    const keyPattern = new RegExp(`^arn:aws:kms:${this.region}:${this.account}:key/(?:[a-f0-9-]{36}|mrk-[a-f0-9]{32})$`);
    const mappingKey = required("s3RecoveryMappingKeyArn", keyPattern);
    const restoredKey = required("s3RecoveryRestoredKeyArn", keyPattern);
    if (mappingKey === restoredKey) throw new Error("S3 recovery mapping and storage keys must differ");

    const taskRole = `arn:aws:iam::${this.account}:role/foodtech-s3-recovery-task-${stage}`;
    const executionRole = `arn:aws:iam::${this.account}:role/foodtech-s3-recovery-execution-${stage}`;
    const group = new logs.LogGroup(this, "WorkerLogs", {
      logGroupName: `/foodtech/${stage}/s3-recovery`, retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const variables = {
      FOODTECH_S3_RECOVERY_ENABLED: "true",
      FOODTECH_S3_RECOVERY_ROLE_ARN: taskRole,
      FOODTECH_S3_RECOVERY_SOURCE_BUCKET: source,
      FOODTECH_S3_RECOVERY_RESTORED_BUCKET: restored,
      FOODTECH_S3_RECOVERY_PREFIX: prefix,
      FOODTECH_S3_RECOVERY_ATTEMPT_ID: attempt,
      FOODTECH_S3_RECOVERY_RESTORE_AT: restoreAt,
      FOODTECH_S3_RECOVERY_PLAN_DIGEST: digest,
      FOODTECH_S3_RECOVERY_MAPPING_KEY_ARN: mappingKey,
      FOODTECH_S3_RECOVERY_RESTORED_KEY_ARN: restoredKey,
    };
    const task = new ecs.CfnTaskDefinition(this, "WorkerTask", {
      family: `foodtech-s3-recovery-${stage}`, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: taskRole, executionRoleArn: executionRole,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{ name: "worker", image, essential: true,
        user: "10001:10001", readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", "foodtech_business_api.s3_recovery_worker"],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": this.region, "awslogs-stream-prefix": "worker",
        } },
      }],
    });
    new CfnOutput(this, "WorkerTaskDefinitionArn", { value: task.ref });
  }
}
