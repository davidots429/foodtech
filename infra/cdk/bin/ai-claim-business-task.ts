import { CfnOutput, CfnParameter, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { claimIntakeOrigin } from "./ai-claim-intake-network.js";
import { claimBusinessTlsName } from "./ai-claim-intake-tls.js";

export class AiClaimBusinessTaskStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim Business API task requires dev and an explicit regional account");
    }

    const parameter = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const image = parameter("BusinessImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/foodtech/business-api@sha256:[a-f0-9]{64}$`,
      "Reviewed Business API image digest");
    const secret = parameter("BusinessTlsBundleArn",
      `^arn:aws:secretsmanager:${region}:${account}:secret:${claimBusinessTlsName}-[A-Za-z0-9]{6}$`,
      "Complete ARN of the separate Business API client TLS secret");
    const key = parameter("BusinessTlsKeyArn",
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$`,
      "Separate KMS key protecting the Business API client TLS secret");
    const version = parameter("BusinessTlsVersion",
      "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
      "Exact reviewed immutable version of the Business API TLS bundle");
    const pool = parameter("UserPoolId", `^${region}_[A-Za-z0-9]+$`, "Existing customer Cognito pool ID");
    const label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    const webOrigin = `https://${label}(?:[.]${label})+`;
    const callback = `^${webOrigin}/[A-Za-z0-9/_-]+$`;
    const auth = {
      FOODTECH_COGNITO_ISSUER: Fn.join("", [`https://cognito-idp.${region}.amazonaws.com/`, pool]),
      FOODTECH_COGNITO_DOMAIN: parameter("CognitoDomain", `^${webOrigin}$`, "Existing managed login domain"),
      FOODTECH_CUSTOMER_CLIENT_ID: parameter("CustomerClientId", "^[A-Za-z0-9]{1,128}$", "Customer App Client ID"),
      FOODTECH_ADMIN_CLIENT_ID: parameter("AdminClientId", "^[A-Za-z0-9]{1,128}$", "Admin App Client ID"),
      FOODTECH_CUSTOMER_CALLBACK: parameter("CustomerCallback", callback, "Registered customer callback"),
      FOODTECH_ADMIN_CALLBACK: parameter("AdminCallback", callback, "Registered admin callback"),
      FOODTECH_CUSTOMER_WEB: parameter("CustomerWeb", `^${webOrigin}$`, "Customer web origin"),
      FOODTECH_ADMIN_WEB: parameter("AdminWeb", `^${webOrigin}$`, "Admin web origin"),
    };

    const taskPrincipal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: taskPrincipal() });
    const business = new iam.Role(this, "BusinessRole", { assumedBy: taskPrincipal() });
    const regional = { StringEquals: { "aws:RequestedRegion": region } };
    const allow = (role: iam.Role, actions: string[], resource: string, conditions: Record<string, object> = regional) =>
      role.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));

    const logGroupName = "/foodtech/dev/claim-business-api";
    const group = new logs.LogGroup(this, "Logs", {
      logGroupName, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const taskFamily = "foodtech-claim-business-api-dev";
    allow(execution, ["ecr:GetAuthorizationToken"], "*");
    allow(execution, ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/foodtech/business-api`);
    allow(execution, ["logs:CreateLogStream", "logs:PutLogEvents"],
      `arn:aws:logs:${region}:${account}:log-group:${logGroupName}:log-stream:app/business/*`);
    allow(execution, ["secretsmanager:GetSecretValue"], secret);
    allow(execution, ["kms:Decrypt"], key, { StringEquals: {
      ...regional.StringEquals,
      "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
      "kms:EncryptionContext:SecretARN": secret,
    } });

    const sessionTable = `arn:aws:dynamodb:${region}:${account}:table/foodtech-auth-sessions-dev`;
    const session = "SESSION#*";
    const allowItems = (action: "dynamodb:GetItem" | "dynamodb:DeleteItem", keys: string[]) => business.addToPolicy(new iam.PolicyStatement({
      actions: [action], resources: [sessionTable], conditions: {
        ...regional,
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": keys },
        Null: { "dynamodb:LeadingKeys": "false" },
        ...(action === "dynamodb:DeleteItem"
          ? { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } }
          : {}),
      },
    }));
    allowItems("dynamodb:GetItem", [session, "USER#????????-????-????-????-????????????"]);
    allowItems("dynamodb:DeleteItem", [session]);
    allow(business, ["cognito-idp:AdminGetUser"], Fn.join("", [
      `arn:aws:cognito-idp:${region}:${account}:userpool/`, pool,
    ]));

    const variables = {
      ...auth,
      FOODTECH_SERVICE: "claim-business-api",
      FOODTECH_STAGE: stage,
      FOODTECH_AUTH_TABLE: "foodtech-auth-sessions-dev",
      FOODTECH_SECURE_COOKIES: "true",
      FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
      FOODTECH_EXTERNAL_GATEWAY_ENABLED: "true",
      FOODTECH_EXTERNAL_GATEWAY_URL: claimIntakeOrigin,
      PYTHONDONTWRITEBYTECODE: "1",
    };
    const fields = {
      FOODTECH_CLAIM_INTAKE_SERVER_CERT_PEM: "server_cert_pem",
      FOODTECH_CLAIM_INTAKE_CLIENT_CERT_PEM: "client_cert_pem",
      FOODTECH_CLAIM_INTAKE_CLIENT_KEY_PEM: "client_key_pem",
    };
    const task = new ecs.CfnTaskDefinition(this, "BusinessTask", {
      family: taskFamily,
      requiresCompatibilities: ["FARGATE"],
      networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      cpu: "256", memory: "512",
      taskRoleArn: business.roleArn, executionRoleArn: execution.roleArn,
      volumes: [{ name: "tls" }],
      containerDefinitions: [{
        name: "business", image, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        mountPoints: [{ sourceVolume: "tls", containerPath: "/run/foodtech-tls", readOnly: false }],
        portMappings: [{ containerPort: 8080, protocol: "tcp" }],
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        secrets: Object.entries(fields).map(([name, field]) => ({
          name, valueFrom: Fn.join("", [secret, `:${field}::`, version]),
        })),
        healthCheck: {
          command: ["CMD", "python", "-c",
            "from http.client import HTTPConnection; client = HTTPConnection('127.0.0.1', 8080, timeout=3); client.request('GET', '/healthz'); raise SystemExit(client.getresponse().status != 200)"],
          interval: 15, timeout: 5, retries: 3, startPeriod: 30,
        },
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "app",
        } },
      }],
    });
    new CfnOutput(this, "BusinessTaskDefinitionArn", { value: task.ref });
    this.templateOptions.description = "Pinned private Business API task for authenticated AI claim routes";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
