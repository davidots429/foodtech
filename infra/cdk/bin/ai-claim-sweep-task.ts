import { CfnOutput, CfnParameter, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";

export class AiClaimSweepTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim sweep requires dev and an explicit regional account");
    }
    const image = new CfnParameter(this, "SweepImageUri", {
      type: "String",
      allowedPattern: `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/foodtech/ai-gateway@sha256:[a-f0-9]{64}$`,
    }).valueAsString;
    const tableName = "foodtech-ai-claims-dev";
    const table = `arn:aws:dynamodb:${region}:${account}:table/${tableName}`;
    const taskPrincipal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const sweepRole = new iam.Role(this, "SweepTaskRole", { assumedBy: taskPrincipal() });
    const regional = { StringEquals: { "aws:RequestedRegion": region } };
    sweepRole.addToPolicy(new iam.PolicyStatement({
      actions: ["dynamodb:Query"], resources: [`${table}/index/claim-expiry`], conditions: {
        ...regional,
        "ForAllValues:StringEquals": {
          "dynamodb:LeadingKeys": Array.from({ length: 8 }, (_, bucket) => `EXPIRY#${bucket}`),
          "dynamodb:Attributes": ["pk", "sk", "expiry_bucket", "attempt_id", "tenant_pseudonym", "expires_at"],
        },
        Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
        StringEqualsIfExists: { "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
      },
    }));
    sweepRole.addToPolicy(new iam.PolicyStatement({
      actions: ["dynamodb:DeleteItem"], resources: [table], conditions: {
        ...regional,
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["CLAIM#*"] },
        Null: { "dynamodb:LeadingKeys": "false" },
        StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
      },
    }));
    const group = new logs.LogGroup(this, "SweepLogs", {
      logGroupName: "/foodtech/dev/ai-claim-sweep",
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: taskPrincipal() });
    const grant = (actions: string[], resource: string) =>
      execution.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions: regional }));
    grant(["ecr:GetAuthorizationToken"], "*");
    grant(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/foodtech/ai-gateway`);
    grant(["logs:CreateLogStream", "logs:PutLogEvents"],
      `arn:aws:logs:${region}:${account}:log-group:${group.logGroupName}:log-stream:sweep/claims/*`);
    const task = new ecs.CfnTaskDefinition(this, "SweepTask", {
      family: "foodtech-ai-claim-sweep-dev", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      cpu: "256", memory: "512", taskRoleArn: sweepRole.roleArn, executionRoleArn: execution.roleArn,
      containerDefinitions: [{
        name: "claims", image, essential: true, user: "10001:10001", readonlyRootFilesystem: true,
        privileged: false, stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
        environment: [
          { name: "FOODTECH_SERVICE", value: "ai-claim-sweeper" },
          { name: "FOODTECH_STAGE", value: stage },
          { name: "FOODTECH_AI_CLAIM_SWEEP_ENABLED", value: "true" },
          { name: "FOODTECH_AI_CLAIM_TABLE", value: tableName },
        ],
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "sweep",
        } },
      }],
    });
    task.node.addDependency(sweepRole.node.findChild("DefaultPolicy"), execution.node.findChild("DefaultPolicy"));
    new CfnOutput(this, "ClaimSweepTaskDefinitionArn", { value: task.ref });
  }
}
