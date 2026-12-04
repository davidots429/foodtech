import { CfnOutput, CfnParameter, CfnRule, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import * as discovery from "aws-cdk-lib/aws-servicediscovery";
import { Construct } from "constructs";
import { claimNamespaceName } from "./ai-claim-intake-network.js";
import { customerCoreChatTlsName } from "./customer-chat-tls.js";
import { customerChatClientFields, customerChatGatewayOrigin, customerChatTlsInjection,
  customerChatTlsParameters } from "./customer-chat-network-contract.js";
import { customerCoreRegistrationTlsName } from "./credential-registration-network-contract.js";
import { identityLinkOrigin, identityLinkTlsParameters } from "./identity-link-runtime.js";
import { customerCoreIdentityLinkTlsName } from "./identity-link-tls.js";

const serviceName = "foodtech-customer-core-api-dev";
const dnsLabel = "core";
export const customerCoreApiHostname = `${dnsLabel}.${claimNamespaceName}`;
export const customerCoreApiPort = 8080;
export const customerCoreLogGroup = "/foodtech/dev/customer-core-api";
export const customerCoreTierTable = "foodtech-tier-requests-dev";
const customerCoreTierKey = "TENANT#????????-????-????-????-????????????";
const sessionTable = "foodtech-auth-sessions-dev";
export const customerCoreCookingTable = "foodtech-cooking-jobs-dev";
const uuid = "????????-????-????-????-????????????";
const customer = `SCOPE#USER#${uuid}`;
const jobKey = `${customer}#JOB#${uuid}`;
const listingKey = `${customer}#JOBS`;
const aggregateKey = `${customer}#AGGREGATE#${"?".repeat(64)}`;
const cookingKeys = [jobKey, listingKey, aggregateKey];
export const customerCoreCookingPermissions = [
  { actions: ["dynamodb:GetItem", "dynamodb:Query"], keys: cookingKeys, operation: "read" as const },
  { actions: ["dynamodb:PutItem", "dynamodb:UpdateItem"], keys: cookingKeys, operation: "mutation" as const },
  { actions: ["dynamodb:ConditionCheckItem"], keys: [jobKey, aggregateKey], operation: "condition-check" as const },
];
const mealKey = `${customer}#COMBI_MEAL#${uuid}`;
const mealSourceKey = `${mealKey}#SOURCE`;
const mealLiveKey = `${mealKey}#LIVE`;
const mealListingKey = `${customer}#COMBI_MEALS`;
const mealRefreshKey = `${customer}#COMBI_REFRESH#${uuid}`;
export const customerCoreCombiFilePermissions = [
  { actions: ["dynamodb:GetItem"], keys: [mealKey, mealSourceKey, mealLiveKey], operation: "read" as const },
  { actions: ["dynamodb:Query"], keys: [mealKey, mealLiveKey], operation: "read" as const },
  { actions: ["dynamodb:Query"], keys: [mealListingKey], operation: "list-meal-refs" as const },
  { actions: ["dynamodb:PutItem"], keys: [mealKey, mealSourceKey, mealListingKey, mealRefreshKey], operation: "mutation" as const },
  { actions: ["dynamodb:UpdateItem"], keys: [mealListingKey], operation: "mutation" as const },
  // Match the recorded live stream on import and block writes over legacy refresh markers.
  { actions: ["dynamodb:ConditionCheckItem"], keys: [mealKey, mealLiveKey], operation: "condition-check" as const },
];

// Keep exact key widths in the identity role. VPC endpoint wildcards need six
// consecutive literal characters next to each wildcard.
const endpointCustomer = "SCOPE#USER#*";
const endpointKeys = new Map<string, string[]>([
  [jobKey, [..."0123456789abcdef"].map(first => `${endpointCustomer}#JOB#${first}*`)],
  [listingKey, [`${endpointCustomer}#JOBS`]],
  [aggregateKey, [`${endpointCustomer}#AGGREGATE#*`]],
  [mealKey, [`${endpointCustomer}#COMBI_MEAL#*`]],
  [mealSourceKey, [`${endpointCustomer}#COMBI_MEAL#*#SOURCE`]],
  [mealLiveKey, [`${endpointCustomer}#COMBI_MEAL#*#LIVE`]],
  [mealListingKey, [`${endpointCustomer}#COMBI_MEALS`]],
  [mealRefreshKey, [`${endpointCustomer}#COMBI_REFRESH#*`]],
  [customerCoreTierKey, ["TENANT#*"]],
]);
export function customerCoreEndpointKeys(keys: string[]): string[] {
  return keys.flatMap(key => {
    const matches = endpointKeys.get(key);
    if (!matches) throw new Error("No endpoint key family for the Customer Core permission");
    return matches;
  });
}
export const customerCoreTierEndpointKeys = customerCoreEndpointKeys([customerCoreTierKey]);

export function customerCoreKeyConditions(keys: string[], equals: Record<string, string>,
  operation: "read" | "mutation" | "condition-check" | "list-meal-refs" = "read") {
  const listMealRefs = operation === "list-meal-refs";
  // DynamoDB already confines ConditionCheckItem to transactions and does not
  // evaluate EnclosingOperation for that permission.
  return {
    "ForAllValues:StringLike": { "dynamodb:LeadingKeys": keys },
    Null: { "dynamodb:LeadingKeys": "false", ...(listMealRefs ? { "dynamodb:Attributes": "false" } : {}) },
    StringEquals: { ...equals,
      ...(operation === "mutation" ? { "dynamodb:EnclosingOperation": "TransactWriteItems" } : {}),
      ...(listMealRefs ? { "dynamodb:Select": "SPECIFIC_ATTRIBUTES" } : {}),
    },
    ...(listMealRefs ? { "ForAllValues:StringEquals": { "dynamodb:Attributes": ["pk", "sk", "meal_batch_id"] } } : {}),
    ...(["mutation", "condition-check"].includes(operation) ? { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } } : {}),
  };
}

// These are the two tier application update shapes, including the pending GSI keys.
const tierSubmissionAttributes = [
  "pk", "sk", "subject", "application_id", "business_name", "business_number_last4",
  "status", "tier", "version", "submitted_at", "queue_status", "queue_sort",
];

export function customerCoreTierSubmissionConditions(equals: Record<string, string>, endpoint = false) {
  const condition = customerCoreKeyConditions(endpoint ? customerCoreTierEndpointKeys : [customerCoreTierKey],
    equals, "mutation");
  return {
    ...condition,
    "ForAllValues:StringEquals": { "dynamodb:Attributes": tierSubmissionAttributes },
    Null: { ...condition.Null, "dynamodb:Attributes": "false" },
  };
}

const refreshContextEquals = {
  "kms:EncryptionContext:purpose": "COGNITO_REFRESH_TOKEN",
  "kms:EncryptionContext:environment": "dev",
  "kms:EncryptionContext:schema_version": "1",
  "kms:EncryptionContext:surface": "customer",
};
const refreshContextLike = { "kms:EncryptionContext:session_hash": "?".repeat(64) };

export function customerCoreRefreshConditions(stringEquals: Record<string, string>, endpoint = false) {
  return {
    StringEquals: { ...stringEquals, ...refreshContextEquals },
    ...(endpoint ? { Null: { "kms:EncryptionContext:session_hash": "false" } } : { StringLike: refreshContextLike }),
  };
}

export class CustomerCoreRuntimeStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("Customer Core runtime requires dev and an explicit regional account");
    }
    const parameter = (name: string, type: string, description: string, allowedPattern?: string) =>
      new CfnParameter(this, name, { type, description, allowedPattern }).valueAsString;
    const input = (name: string, pattern: string, description: string) => parameter(name, "String", description, pattern);
    const mode = this.node.tryGetContext("customerCoreRuntimeMode") ?? "service";
    if (mode !== "service" && mode !== "access-only") {
      throw new Error("Customer Core runtime mode must be service or access-only");
    }
    const accessOnly = mode === "access-only";
    const withdrawalMode = this.node.tryGetContext("includeCustomerCoreWithdrawal") ?? "false";
    if (withdrawalMode !== "false" && withdrawalMode !== "true") {
      throw new Error("Customer Core withdrawal mode must be true or false");
    }
    const withdrawalEnabled = withdrawalMode === "true";
    const chatEnabled = this.node.tryGetContext("includeCustomerLocalChat") === "true";
    const registrationEnabled = this.node.tryGetContext("includePrivateCredentialRegistration") === "true";
    const identityLinkEnabled = this.node.tryGetContext("includePrivateIdentityLink") === "true";
    if (identityLinkEnabled && account !== "573693340100") {
      throw new Error("Customer Core identity link requires the Foodtech Sydney development account");
    }
    if (accessOnly && (chatEnabled || registrationEnabled)) {
      throw new Error("Customer Core access-only mode cannot include chat or registration TLS");
    }
    const businessRepository = "foodtech/business-api";
    const image = accessOnly ? undefined : input("CoreImageUri",
      `^${account}[.]dkr[.]ecr[.]${region}[.]amazonaws[.]com/${businessRepository}@sha256:[a-f0-9]{64}$`,
      "Business API image digest reviewed for the customer-core-business-api launcher");
    const pool = input("UserPoolId", `^${region}_[A-Za-z0-9]+$`, "Reviewed shared Cognito user pool");
    const label = "[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?";
    const origin = `https://${label}(?:[.]${label})+`;
    const browser = accessOnly ? undefined : {
      domain: input("CognitoDomain", `^${origin}$`, "Registered Cognito managed login HTTPS origin"),
      customerId: input("CustomerClientId", "^[A-Za-z0-9]{1,128}$", "Registered customer App Client ID"),
      adminId: input("AdminClientId", "^[A-Za-z0-9]{1,128}$", "Separate App Client required by shared BFF settings"),
      customerWeb: input("CustomerWeb", `^${origin}$`, "Customer web origin"),
      adminWeb: input("AdminWeb", `^${origin}$`, "Admin web origin for shared BFF settings"),
    };
    const refreshKey = input("AuthRefreshKeyArn",
      `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
      "Reviewed refresh key matching the Core VPC endpoint and shared session writer");
    const chat = chatEnabled ? customerChatTlsParameters(this, "CustomerCoreChat", customerCoreChatTlsName) : undefined;
    const identityLink = identityLinkEnabled && !accessOnly
      ? identityLinkTlsParameters(this, "CustomerCoreIdentityLink", customerCoreIdentityLinkTlsName)
      : undefined;
    const cookingEnabled = this.node.tryGetContext("includeCustomerCoreCooking") === "true";
    const combiFileEnabled = this.node.tryGetContext("includeCustomerCoreCombiFile") === "true";
    if (combiFileEnabled && !cookingEnabled) {
      throw new Error("Customer Combi file import requires the Customer Core cooking configuration");
    }
    const registration = registrationEnabled ? {
      secret: input("CustomerCoreRegistrationTlsMaterialArn",
        `^arn:aws:secretsmanager:${region}:${account}:secret:${customerCoreRegistrationTlsName}-[A-Za-z0-9]{6}$`,
        "Complete ARN of the separate Core registration client TLS bundle"),
      key: input("CustomerCoreRegistrationTlsKeyArn",
        `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$`,
        "Dedicated KMS key protecting Core registration TLS"),
      version: input("CustomerCoreRegistrationTlsVersionId",
        "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
        "Exact reviewed immutable version of the Core registration TLS bundle"),
    } : undefined;
    const network = accessOnly ? undefined : {
      vpc: parameter("VpcId", "AWS::EC2::VPC::Id", "VPC from the reviewed AI claim foundation"),
      subnet: parameter("BusinessSubnetId", "AWS::EC2::Subnet::Id", "Private subnet with the reviewed Cognito route"),
      core: parameter("CustomerCoreApiSecurityGroupId", "AWS::EC2::SecurityGroup::Id",
        "Dedicated Core group from the foundation"),
      namespace: input("ClaimNamespaceId", "^ns-[a-z0-9]+$", "Existing private namespace in the reviewed VPC"),
      cluster: input("ClusterArn", `^arn:aws:ecs:${region}:${account}:cluster/foodtech-ai-claim-private-dev$`,
        "Existing private ECS cluster from the reviewed foundation"),
    };
    if (browser && network) {
      new CfnRule(this, "CoreRuntimeInputs", { assertions: [
        { assert: Fn.conditionEachMemberIn(Fn.valueOfAll("AWS::EC2::Subnet::Id", "VpcId"), [network.vpc]),
          assertDescription: "Core subnet must belong to the reviewed VPC" },
        { assert: Fn.conditionNot(Fn.conditionEquals(browser.customerId, browser.adminId)),
          assertDescription: "Customer and administrator App Clients must differ" },
        ...(registration ? [{ assert: Fn.conditionNot(Fn.conditionEquals(refreshKey, registration.key)),
          assertDescription: "Core session refresh and registration TLS keys must differ" }] : []),
        ...(chat ? [refreshKey, ...(registration ? [registration.key] : [])].map(other => ({
          assert: Fn.conditionNot(Fn.conditionEquals(other, chat.key!)),
          assertDescription: "Core chat TLS must use its own storage key",
        })) : []),
        ...(identityLink ? [refreshKey, ...(registration ? [registration.key] : []), ...(chat?.key ? [chat.key] : [])]
          .map(other => ({
            assert: Fn.conditionNot(Fn.conditionEquals(other, identityLink.key)),
            assertDescription: "Core identity link must use its own TLS storage key",
          })) : []),
      ] });
    }

    const taskPrincipal = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
      StringEquals: { "aws:SourceAccount": account },
      ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    });
    const execution = new iam.Role(this, "ExecutionRole", { assumedBy: taskPrincipal() });
    const business = new iam.Role(this, "BusinessRole", { assumedBy: taskPrincipal() });
    const regional = { "aws:RequestedRegion": region };
    const allow = (role: iam.Role, actions: string[], resource: string,
      conditions: Record<string, object> = { StringEquals: regional }) =>
      role.addToPolicy(new iam.PolicyStatement({ actions, resources: [resource], conditions }));
    const group = new logs.LogGroup(this, "Logs", {
      logGroupName: customerCoreLogGroup, retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const logStreamArn = `arn:aws:logs:${region}:${account}:log-group:${customerCoreLogGroup}:log-stream:app/core/*`;
    allow(execution, ["ecr:GetAuthorizationToken"], "*");
    allow(execution, ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/${businessRepository}`);
    allow(execution, ["logs:CreateLogStream", "logs:PutLogEvents"], logStreamArn);
    for (const bundle of [registration, chat, identityLink]) {
      if (!bundle) continue;
      allow(execution, ["secretsmanager:GetSecretValue"], bundle.secret, {
        StringEquals: { ...regional, "secretsmanager:VersionId": bundle.version },
      });
      allow(execution, ["kms:Decrypt"], bundle.key!, { StringEquals: {
        ...regional,
        "kms:ViaService": `secretsmanager.${region}.amazonaws.com`,
        "kms:EncryptionContext:SecretARN": bundle.secret,
        "kms:EncryptionContext:SecretVersionId": bundle.version,
      } });
    }

    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/${name}`;
    const scopedKeys = (keys: string[]) => customerCoreKeyConditions(keys, regional);
    const sessions = `CUSTOMER#SESSION#${"?".repeat(43)}`;
    const flows = `CUSTOMER#FLOW#${"?".repeat(43)}`;
    const user = `USER#${uuid}`;
    const fence = "CONTROL#PRINCIPAL_ENROLLMENT";
    // The customer launcher and private Claim reader must share the scoped keys.
    allow(business, ["dynamodb:PutItem", "dynamodb:DeleteItem"], table(sessionTable), scopedKeys([flows]));
    allow(business, ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"],
      table(sessionTable), scopedKeys([sessions]));
    allow(business, ["dynamodb:GetItem"], table(sessionTable), scopedKeys([user, fence]));
    allow(business, ["dynamodb:ConditionCheckItem"], table(sessionTable),
      customerCoreKeyConditions([fence, user], regional, "condition-check"));
    allow(business, ["dynamodb:UpdateItem"], table(sessionTable), {
      ...scopedKeys([user]),
      "ForAllValues:StringEquals": { "dynamodb:Attributes": ["pk", "epoch"] },
      Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
      StringEquals: { ...regional, "dynamodb:EnclosingOperation": "TransactWriteItems" },
      StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
    });
    if (withdrawalEnabled) {
      allow(business, ["dynamodb:UpdateItem"], table(sessionTable), {
        ...scopedKeys([user]),
        "ForAllValues:StringEquals": { "dynamodb:Attributes": [
          "pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id",
          "withdrawal_requested_at", "withdrawal_deadline", "withdrawal_epoch", "withdrawal_dispatch_state",
        ] },
        Null: {
          "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false", "dynamodb:EnclosingOperation": "true",
        },
        StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
      });
    }
    allow(business, ["dynamodb:GetItem"], table(customerCoreTierTable), scopedKeys([customerCoreTierKey]));
    allow(business, ["dynamodb:UpdateItem"], table(customerCoreTierTable), customerCoreTierSubmissionConditions(regional));
    if (cookingEnabled) {
      for (const { actions, keys, operation } of [
        ...customerCoreCookingPermissions, ...(combiFileEnabled ? customerCoreCombiFilePermissions : []),
      ]) {
        allow(business, actions, table(customerCoreCookingTable), customerCoreKeyConditions(keys, regional, operation));
      }
    }
    // Refresh/revoke/TOTP operations use Cognito caller-provided tokens, not IAM.
    allow(business, ["cognito-idp:AdminGetUser"], Fn.join("", [
      `arn:aws:cognito-idp:${region}:${account}:userpool/`, pool,
    ]));
    allow(business, ["kms:GenerateDataKey", "kms:Decrypt"], refreshKey, customerCoreRefreshConditions(regional));

    this.templateOptions.description = accessOnly
      ? "Customer Core access and retained logs for independent development review"
      : "Stopped private customer Core API for development authentication and customer home";
    this.templateOptions.metadata = {
      AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" },
      ...(accessOnly ? { "com.aws.cloudformation.Context": {
        must: ["Reuse the Cognito pool and refresh key on the initial service-mode update",
          "Keep the reviewed cooking and Combi file options and stage the service at desired count zero"],
        ref: [{ at: "infra/cdk/README.md", has: "Customer Core access-only transition" }],
      } } : {}),
    };
    new CfnOutput(this, "CustomerCoreBusinessRoleArn", { value: business.roleArn });
    if (identityLinkEnabled) new CfnOutput(this, "CustomerCoreExecutionRoleArn", { value: execution.roleArn });
    if (!image || !browser || !network) return;

    const desired = new CfnParameter(this, "DesiredCount", {
      type: "Number", default: 0, allowedValues: ["0", "1"],
      description: "Keep stopped until the Customer Core service start is reviewed",
    });
    const { domain, customerId, adminId, customerWeb, adminWeb } = browser;
    const { subnet, core, namespace, cluster } = network;

    const variables = {
      FOODTECH_SERVICE: "customer-core-business-api",
      FOODTECH_STAGE: stage,
      FOODTECH_ENVIRONMENT: stage,
      FOODTECH_AUTH_TABLE: sessionTable,
      FOODTECH_TIER_TABLE: customerCoreTierTable,
      ...(cookingEnabled ? { FOODTECH_CUSTOMER_CORE_COOKING_TABLE: customerCoreCookingTable } : {}),
      ...(combiFileEnabled ? { FOODTECH_CUSTOMER_CORE_COMBI_FILE_ENABLED: "true" } : {}),
      FOODTECH_COGNITO_ISSUER: Fn.join("", [`https://cognito-idp.${region}.amazonaws.com/`, pool]),
      FOODTECH_COGNITO_DOMAIN: domain,
      FOODTECH_CUSTOMER_CLIENT_ID: customerId,
      FOODTECH_ADMIN_CLIENT_ID: adminId,
      FOODTECH_CUSTOMER_CALLBACK: Fn.join("", [customerWeb, "/api/auth/customer/callback"]),
      FOODTECH_ADMIN_CALLBACK: Fn.join("", [adminWeb, "/api/auth/admin/callback"]),
      FOODTECH_CUSTOMER_WEB: customerWeb,
      FOODTECH_ADMIN_WEB: adminWeb,
      FOODTECH_AUTH_REFRESH_KEY_ARN: refreshKey,
      FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: "true",
      FOODTECH_SECURE_COOKIES: "true",
      PYTHONDONTWRITEBYTECODE: "1",
      ...(withdrawalEnabled ? { FOODTECH_ACCOUNT_WITHDRAWAL_ENABLED: "true" } : {}),
      ...(registration ? { FOODTECH_PRIVATE_REGISTRATION_ENABLED: "true" } : {}),
      ...(chat ? { FOODTECH_CUSTOMER_CHAT_ENABLED: "true", FOODTECH_CUSTOMER_CHAT_URL: customerChatGatewayOrigin } : {}),
      ...(identityLink ? {
        FOODTECH_CUSTOMER_IDENTITY_LINK_ENABLED: "true", FOODTECH_CUSTOMER_IDENTITY_LINK_URL: identityLinkOrigin,
      } : {}),
    };
    const registrationTlsFields = {
      FOODTECH_REGISTRATION_PINNED_SERVER_CERT_PEM: "server_cert_pem",
      FOODTECH_REGISTRATION_CORE_CLIENT_CERT_PEM: "client_cert_pem",
      FOODTECH_REGISTRATION_CORE_CLIENT_KEY_PEM: "client_key_pem",
    };
    const secrets = [
      ...(registration ? Object.entries(registrationTlsFields).map(([name, field]) => ({
        name, valueFrom: Fn.join("", [registration.secret, `:${field}::`, registration.version]),
      })) : []),
      ...(chat ? customerChatTlsInjection(chat, "", customerChatClientFields) : []),
      ...(identityLink ? Object.entries(customerChatClientFields).map(([name, field]) => ({
        name: `FOODTECH_CUSTOMER_IDENTITY_LINK_${name}_PEM`,
        valueFrom: Fn.join("", [identityLink.secret, `:${field}::`, identityLink.version]),
      })) : []),
    ];
    const task = new ecs.CfnTaskDefinition(this, "CoreTask", {
      family: serviceName, cpu: "256", memory: "512",
      requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      taskRoleArn: business.roleArn, executionRoleArn: execution.roleArn,
      ...(secrets.length ? { volumes: [{ name: "tls" }] } : {}),
      containerDefinitions: [{
        name: "core", image, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        environment: Object.entries(variables).map(([name, value]) => ({ name, value })),
        ...(secrets.length ? {
          mountPoints: [{ sourceVolume: "tls", containerPath: "/run/foodtech-tls", readOnly: false }], secrets,
        } : {}),
        portMappings: [{ containerPort: customerCoreApiPort, protocol: "tcp" }],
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

    // CustomerWebRuntime owns the proxy-to-Core rules. The foundation group starts with no ingress.
    const records = new discovery.CfnService(this, "CoreRecords", {
      name: dnsLabel, namespaceId: namespace,
      dnsConfig: { routingPolicy: "MULTIVALUE", dnsRecords: [{ type: "A", ttl: 10 }] },
      healthCheckCustomConfig: { failureThreshold: 1 },
    });
    const service = new ecs.CfnService(this, "CoreService", {
      serviceName, cluster, taskDefinition: task.ref, desiredCount: desired.valueAsNumber,
      launchType: "FARGATE", platformVersion: "1.4.0",
      deploymentController: { type: "ECS" },
      deploymentConfiguration: {
        minimumHealthyPercent: 0, maximumPercent: 100,
        deploymentCircuitBreaker: { enable: true, rollback: true },
      },
      networkConfiguration: { awsvpcConfiguration: {
        assignPublicIp: "DISABLED", subnets: [subnet], securityGroups: [core],
      } },
      serviceRegistries: [{ registryArn: records.attrArn }],
      enableExecuteCommand: false,
    });
    new CfnOutput(this, "CustomerCoreApiHostname", { value: customerCoreApiHostname });
    new CfnOutput(this, "CustomerCoreApiPort", { value: String(customerCoreApiPort) });
    new CfnOutput(this, "CoreTaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "CoreServiceArn", { value: service.ref });
  }
}
