import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";
import { adminApiRepository, adminAuthTable, adminDynamoPermissions, adminExecutionPermissions, adminPort,
  adminRefreshPermissions, adminTierTable, adminWebRepository } from "./admin-private-permissions.js";

export const adminApiDnsLabel = "admin-api";
export const adminApiTaskFamily = "foodtech-admin-business-api-dev";
export const adminWebTaskFamily = "foodtech-admin-web-dev";
export const adminApiUpstream = `${adminApiDnsLabel}.${claimNamespaceName}:${adminPort}`;

export class AdminPrivateTasksStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Private admin tasks require dev and an explicit regional account");
    }
    const parameter = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const image = (name: string, repo: string) => parameter(name,
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${repo}@sha256:[a-f0-9]{64}$`, "Reviewed immutable image digest");
    const apiImage = image("AdminApiImageUri", adminApiRepository);
    const webImage = image("AdminWebImageUri", adminWebRepository);
    const pool = parameter("UserPoolId", `^${region}_[A-Za-z0-9]+$`, "Reviewed shared Cognito development pool");
    const clientId = (name: string, description: string) => parameter(name, "^[A-Za-z0-9]{1,128}$", description);
    const adminClient = clientId("AdminClientId", "Reviewed App Client for direct administrator password and TOTP");
    const customerClient = clientId("CustomerClientId", "Customer App Client ID for the separation check only");
    const label = "[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?";
    const origin = `^https://${label}(?:[.]${label})+(?::443)?$`;
    const domain = parameter("CognitoDomain", origin, "Reviewed Cognito HTTPS logout origin");
    const adminWeb = parameter("AdminWeb", origin, "Reviewed administrator HTTPS browser origin");
    const refreshKey = parameter("AdminRefreshKeyArn",
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
      "Reviewed session refresh key with administrator encryption context access");
    const upstream = new CfnParameter(this, "AdminApiUpstream", {
      type: "String", allowedValues: [adminApiUpstream],
      description: "Reviewed private DNS and port for the administrator API only",
    }).valueAsString;
    new CfnRule(this, "SeparateAdminClient", { assertions: [{
      assert: Fn.conditionNot(Fn.conditionEquals(adminClient, customerClient)),
      assertDescription: "Administrator and customer App Clients must differ",
    }] });

    const taskPrincipal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const regional = { "aws:RequestedRegion": region };
    const allow = (role: iam.Role, actions: string[], resource: string,
      conditions: Record<string, object> = { StringEquals: regional }) =>
      role.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
    const business = new iam.Role(this, "AdminApiRole", { assumedBy: taskPrincipal() });
    for (const { actions, resource, conditions } of adminDynamoPermissions(account, region, regional)) {
      allow(business, actions, resource, conditions);
    }
    allow(business, ["cognito-idp:AdminGetUser", "cognito-idp:AdminListGroupsForUser"],
      Fn.join("", [`arn:aws:cognito-idp:${region}:${account}:userpool/`, pool]));
    const refresh = adminRefreshPermissions(refreshKey, regional);
    allow(business, refresh.actions, refresh.resource, refresh.conditions);

    const definition = (kind: "Api" | "Web", name: "bff" | "web", imageUri: string,
      user: string, variables: Record<string, string>, command: string[]) => {
      const { logGroupName, token, pull, logs: streams } = adminExecutionPermissions(name, account, region);
      const group = new logs.LogGroup(this, `Admin${kind}Logs`, {
        logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
      });
      const execution = new iam.Role(this, `Admin${kind}ExecutionRole`, { assumedBy: taskPrincipal() });
      for (const { actions, resource } of [token, pull, streams]) allow(execution, actions, resource);
      const task = new ecs.CfnTaskDefinition(this, `Admin${kind}Task`, {
        family: name === "bff" ? adminApiTaskFamily : adminWebTaskFamily,
        requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
        runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
        executionRoleArn: execution.roleArn, cpu: "256", memory: "512",
        ...(name === "bff" ? { taskRoleArn: business.roleArn } : { volumes: [{ name: "proxy-tmp" }] }),
        containerDefinitions: [{
          name, image: imageUri, essential: true, user, readonlyRootFilesystem: true, privileged: false,
          stopTimeout: 30, linuxParameters: { capabilities: { drop: ["ALL"] } },
          ...(name === "web" ? {
            mountPoints: [{ sourceVolume: "proxy-tmp", containerPath: "/tmp", readOnly: false }],
          } : {}),
          environment: Object.entries(variables).map(([key, value]) => ({ name: key, value })),
          portMappings: [{ containerPort: adminPort, protocol: "tcp" }],
          healthCheck: { command, interval: 15, retries: 3, timeout: 5, startPeriod: 30 },
          logConfiguration: { logDriver: "awslogs", options: {
            "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
          } },
        }],
      });
      task.node.addDependency(execution.node.findChild("DefaultPolicy"));
      if (name === "bff") task.node.addDependency(business.node.findChild("DefaultPolicy"));
      new CfnOutput(this, `Admin${kind}TaskArn`, { value: task.ref });
      new CfnOutput(this, `Admin${kind}ExecutionRoleArn`, { value: execution.roleArn });
    };
    definition("Api", "bff", apiImage, "10001:10001", {
      FOODTECH_SERVICE: "admin-business-api", FOODTECH_STAGE: "dev", FOODTECH_ENVIRONMENT: "dev",
      FOODTECH_AUTH_TABLE: adminAuthTable, FOODTECH_TIER_TABLE: adminTierTable, FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
      FOODTECH_COGNITO_ISSUER: Fn.join("", [`https://cognito-idp.${region}.amazonaws.com/`, pool]),
      FOODTECH_COGNITO_DOMAIN: domain, FOODTECH_ADMIN_CLIENT_ID: adminClient,
      FOODTECH_CUSTOMER_CLIENT_ID: customerClient, FOODTECH_ADMIN_WEB: adminWeb,
      FOODTECH_AUTH_REFRESH_KEY_ARN: refreshKey, FOODTECH_SECURE_COOKIES: "true", PYTHONDONTWRITEBYTECODE: "1",
    }, ["CMD", "python", "-c",
      "from http.client import HTTPConnection; client = HTTPConnection('127.0.0.1', 8080, timeout=3); client.request('GET', '/healthz'); raise SystemExit(client.getresponse().status != 200)"]);
    definition("Web", "web", webImage, "101:101", { FOODTECH_ADMIN_API_UPSTREAM: upstream },
      ["CMD", "wget", "-q", "-T", "3", "-O", "/dev/null", `http://127.0.0.1:${adminPort}/healthz`]);
    new CfnOutput(this, "AdminApiRoleArn", { value: business.roleArn });
    this.templateOptions.description = "Private administrator API and web task definitions for development";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
