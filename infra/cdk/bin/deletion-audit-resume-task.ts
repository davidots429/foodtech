import { CfnOutput, CfnParameter, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { deletionAuditPublisherRoleName } from "./deletion-audit-publisher-access.js";

export class DeletionAuditResumeTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    if (stage !== "dev" || Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account)
        || this.region !== "ap-southeast-2") {
      throw new Error("deletion audit resume task requires dev and an explicit regional account");
    }
    const image = this.node.tryGetContext("deletionAuditMaintenanceImage");
    const prefix = `${this.account}.dkr.ecr.${this.region}.amazonaws.com/foodtech/maintenance-dev@sha256:`;
    if (typeof image !== "string" || !image.startsWith(prefix) || !/^[a-f0-9]{64}$/.test(image.slice(prefix.length))) {
      throw new Error("deletionAuditMaintenanceImage requires a reviewed maintenance image digest");
    }
    const bucketKey = new CfnParameter(this, "AuditBucketKeyArn", {
      type: "String", description: "Reviewed Event Audit bucket encryption key",
      allowedPattern: `^arn:aws:kms:${this.region}:${this.account}:key/(?:[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|mrk-[a-f0-9]{32})$`,
    });
    const publisher = `arn:aws:iam::${this.account}:role/${deletionAuditPublisherRoleName}`;
    const group = new logs.LogGroup(this, "WorkerLogs", {
      logGroupName: "/foodtech/dev/deletion-audit-resume",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const execution = new iam.Role(this, "ExecutionRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
        StringEquals: { "aws:SourceAccount": this.account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${this.region}:${this.account}:*` },
      } }),
    });
    const scoped = { StringEquals: { "aws:RequestedRegion": this.region } };
    const executionPolicy = new iam.Policy(this, "ExecutionAccess", {
      roles: [execution],
      statements: [
        new iam.PolicyStatement({
          actions: ["ecr:GetAuthorizationToken"], resources: ["*"], conditions: scoped,
        }),
        new iam.PolicyStatement({
          actions: ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
          resources: [`arn:aws:ecr:${this.region}:${this.account}:repository/foodtech/maintenance-dev`], conditions: scoped,
        }),
        new iam.PolicyStatement({
          actions: ["logs:CreateLogStream", "logs:PutLogEvents"],
          resources: [`arn:aws:logs:${this.region}:${this.account}:log-group:${group.logGroupName}:log-stream:worker/worker/*`],
          conditions: scoped,
        }),
      ],
    });
    const outboxEnvironment = this.node.tryGetContext("deletionAuditOutboxDelivery") === "true"
      ? [{ name: "FOODTECH_DELETION_AUDIT_OUTBOX_ENABLED", value: "true" }] : [];
    const task = new ecs.CfnTaskDefinition(this, "WorkerTask", {
      family: "foodtech-deletion-audit-resume-dev",
      requiresCompatibilities: ["FARGATE"],
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      networkMode: "awsvpc", cpu: "256", memory: "512", taskRoleArn: publisher, executionRoleArn: execution.roleArn,
      containerDefinitions: [{
        name: "worker", image, essential: true, user: "10001:10001", privileged: false, readonlyRootFilesystem: true,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        stopTimeout: 30,
        entryPoint: ["python", "-m", "foodtech_business_api.deletion_audit_resume_worker"],
        environment: [
          { name: "FOODTECH_DELETION_AUDIT_RESUME_ENABLED", value: "true" },
          { name: "FOODTECH_DELETION_AUDIT_ROLE_ARN", value: publisher },
          { name: "FOODTECH_DELETION_AUDIT_STORAGE_KEY_ARN", value: bucketKey.valueAsString },
          ...outboxEnvironment,
        ],
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": this.region, "awslogs-stream-prefix": "worker",
        } },
      }],
    });
    task.node.addDependency(executionPolicy);
    new CfnOutput(this, "DeletionAuditResumeTaskArn", { value: task.ref });
  }
}
