import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as route53 from "aws-cdk-lib/aws-route53";
import { addClaimWorkerSubnet } from "./ai-claim-worker-network.js";
import { adminDynamoPermissions, adminExecutionPermissions, adminPort, adminRefreshPermissions }
  from "./admin-private-permissions.js";
import { addCustomerIngressSubnets } from "./customer-web-ingress.js";
import { Construct } from "constructs";
import { customerWebRepositoryName, customerWebLogGroupName } from "./customer-web-runtime.js";
import { customerChatGatewayInferenceTlsName, customerChatGatewayTlsName, customerChatInferenceTlsName, customerCoreChatTlsName } from "./customer-chat-tls.js";
import { customerChatGatewayLogGroup, customerChatGatewayPort, customerChatInferenceExecutionRole,
  customerChatInferenceLabel, customerChatInferenceLogGroup, customerChatInferenceLogStreams, customerChatInferencePort,
  customerChatManagedInferenceMode, customerChatModelRepository, customerChatNamespace, customerChatTlsParameters } from "./customer-chat-network-contract.js";
import { claimIntakeTlsName, claimBusinessTlsName } from "./ai-claim-intake-tls.js";
import { customerCoreCombiFilePermissions, customerCoreCookingPermissions, customerCoreCookingTable, customerCoreKeyConditions,
  customerCoreEndpointKeys, customerCoreLogGroup, customerCoreRefreshConditions, customerCoreTierEndpointKeys,
  customerCoreTierSubmissionConditions, customerCoreTierTable } from "./customer-core-runtime.js";
import { credentialRegistrationLogGroup, credentialRegistrationPort, credentialRegistrationRepository, credentialRegistrationRolePattern,
  credentialRegistrationTlsName, customerCoreRegistrationTlsName } from "./credential-registration-network-contract.js";

import { identityLinkTaskRoleName } from "./identity-link-access.js";
import { customerCoreIdentityLinkTlsName, identityLinkTlsName } from "./identity-link-tls.js";

const identityLinkPort = 8451;
const identityLinkExecutionRoleName = "foodtech-identity-link-execution-dev";
const identityLinkTables = ["auth-sessions", "identity-vault", "link-capsule"];

export class AiClaimPrivateFoundationStack extends Stack {
  override get availabilityZones(): string[] { return [Fn.ref("AvailabilityZone")]; }

  constructor(scope: Construct, id: string, props: StackProps, stage: string, mode: string, includeCustomerProxy: boolean) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || Token.isUnresolved(account) || !/^\d{12}$/.test(account) || region !== "ap-southeast-2") {
      throw new Error("AI claim private foundation requires dev and an explicit regional account");
    }
    if (mode !== "isolated" && mode !== "cognito-access") {
      throw new Error("AI claim private foundation mode must be isolated or cognito-access");
    }
    const cognitoAccess = mode === "cognito-access";
    const adminEnabled = this.node.tryGetContext("includePrivateAdmin") === "true";
    if (adminEnabled && !cognitoAccess) {
      throw new Error("Private administrator connectivity requires the existing Cognito access route");
    }
    const coreEnabled = this.node.tryGetContext("includeCustomerCoreApi") === "true";
    if (coreEnabled && (!cognitoAccess || !includeCustomerProxy)) {
      throw new Error("Customer Core requires the Cognito route and dedicated customer proxy");
    }
    const chatEnabled = this.node.tryGetContext("includeCustomerLocalChat") === "true";
    if (chatEnabled && !coreEnabled) {
      throw new Error("Private customer chat requires the Customer Core foundation lane");
    }
    const inferenceMode = this.node.tryGetContext("customerChatInferenceMode") ?? "static";
    const managedInferenceEnabled = inferenceMode === customerChatManagedInferenceMode;
    if ((!managedInferenceEnabled && inferenceMode !== "static") || (managedInferenceEnabled && !chatEnabled)) {
      throw new Error("Managed Fargate inference requires the opt-in customer chat foundation lane");
    }
    const registrationEnabled = this.node.tryGetContext("includePrivateCredentialRegistration") === "true";
    if (registrationEnabled && !coreEnabled) {
      throw new Error("Private credential registration requires the Customer Core foundation lane");
    }
    const identityLinkMode = this.node.tryGetContext("includePrivateIdentityLink") ?? "false";
    if (identityLinkMode !== "false" && identityLinkMode !== "true") {
      throw new Error("Private identity link mode must be true or false");
    }
    const identityLinkEnabled = identityLinkMode === "true";
    if (identityLinkEnabled && (!coreEnabled || account !== "573693340100")) {
      throw new Error("Private identity link requires the Sydney development account and Customer Core foundation lane");
    }
    const cookingEnabled = this.node.tryGetContext("includeCustomerCoreCooking") === "true";
    if (cookingEnabled && !coreEnabled) {
      throw new Error("Customer cooking requires the Customer Core foundation lane");
    }
    const combiFileEnabled = this.node.tryGetContext("includeCustomerCoreCombiFile") === "true";
    if (combiFileEnabled && !cookingEnabled) {
      throw new Error("Customer Combi file import requires the Customer Core cooking configuration");
    }
    const workerEgress = this.node.tryGetContext("includeAiClaimWorkerEgress") === "true";
    const workerAwsOnly = this.node.tryGetContext("includeAiClaimWorkerAwsOnly") === "true";
    if (workerEgress && workerAwsOnly) {
      throw new Error("Choose one AI Claim Worker network option");
    }
    new CfnParameter(this, "AvailabilityZone", {
      type: "AWS::EC2::AvailabilityZone::Name", allowedPattern: "^ap-southeast-2[a-z]$",
    });
    const parameter = (name: string, allowedPattern: string, description: string) =>
      new CfnParameter(this, name, { type: "String", allowedPattern, description }).valueAsString;
    const prefix = (name: string) => parameter(`${name}PrefixListId`, "^pl-(?:[a-f0-9]{8}|[a-f0-9]{17})$",
      `AWS-managed regional ${name} prefix list`);
    const s3Prefix = prefix("S3"), dynamoPrefix = prefix("DynamoDb");
    const key = (name: string) => parameter(name,
      `^arn:aws:kms:${region}:${account}:key/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`, "Reviewed KMS key ARN");
    const envelope = key("ClaimEnvelopeKeyArn"), pseudonym = key("ClaimPseudonymKeyArn"), vault = key("CredentialVaultKeyArn");
    const refreshKey = coreEnabled ? key("CustomerCoreAuthRefreshKeyArn") : undefined;
    const taskRoleArn = `^arn:aws:iam::${account}:role/[A-Za-z0-9+=,.@_-]{1,64}$`;
    const coreRole = coreEnabled ? parameter("CustomerCoreBusinessRoleArn", taskRoleArn,
      "Exact business role ARN output from the reviewed Customer Core access or service stack") : undefined;
    const adminRole = (name: string) => parameter(name, taskRoleArn,
      "Exact role ARN output from the reviewed private administrator task definitions");
    const admin = adminEnabled ? {
      api: adminRole("AdminApiRoleArn"),
      apiExecution: adminRole("AdminApiExecutionRoleArn"),
      webExecution: adminRole("AdminWebExecutionRoleArn"),
      refreshKey: key("AdminRefreshKeyArn"),
    } : undefined;
    const adminRoles = admin ? [admin.api, admin.apiExecution, admin.webExecution] : [];
    const tls = (name: string, path: string) => parameter(name,
      `^arn:aws:secretsmanager:${region}:${account}:secret:${path}-[a-zA-Z0-9]{6}$`,
      "Reviewed complete Secrets Manager TLS ARN for this peer");
    const intakeTls = tls("IntakeTlsMaterialArn", claimIntakeTlsName);
    const businessTls = tls("BusinessTlsMaterialArn", claimBusinessTlsName);
    const chat = chatEnabled ? {
      core: customerChatTlsParameters(this, "CustomerCoreChat", customerCoreChatTlsName, false),
      gateway: customerChatTlsParameters(this, "ChatGateway", customerChatGatewayTlsName, false),
      relayClient: customerChatTlsParameters(this, "ChatGatewayInference", customerChatGatewayInferenceTlsName, false),
    } : undefined;
    const managedInference = managedInferenceEnabled
      ? customerChatTlsParameters(this, "ChatInference", customerChatInferenceTlsName, false) : undefined;
    const staticInference = chat && !managedInference ? {
      hostIp: parameter("CustomerChatInferencePrivateIp", "^10[.]45[.]0[.](?:[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-4])$",
        "Reviewed static role-free inference host private IPv4 in the foundation VPC"),
      hostGroup: new CfnParameter(this, "CustomerChatInferenceHostSecurityGroupId", {
        type: "AWS::EC2::SecurityGroup::Id", description: "Dedicated group attached to the reviewed inference host private ENI",
      }).valueAsString,
      zone: parameter("CustomerChatHostedZoneId", "^Z[A-Z0-9]+$",
        "Hosted zone ID of the existing ai-claim.foodtech.internal private Cloud Map namespace in this VPC"),
    } : undefined;
    const registration = registrationEnabled ? {
      serverTls: tls("RegistrationTlsMaterialArn", credentialRegistrationTlsName),
      coreTls: tls("CustomerCoreRegistrationTlsMaterialArn", customerCoreRegistrationTlsName),
      role: parameter("CredentialRegistrationTaskRoleArn", credentialRegistrationRolePattern(account),
        "Existing registration task role from the reviewed Credential Vault stack"),
      transferKey: key("CredentialTransferKeyArn"),
      pseudonymKey: key("CredentialPseudonymKeyArn"),
    } : undefined;
    const identityLinkVersion = (name: string) => parameter(name,
      "^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$",
      "Reviewed immutable TLS Secret version ID");
    const identityLink = identityLinkEnabled ? {
      taskRole: `arn:aws:iam::${account}:role/${identityLinkTaskRoleName}`,
      executionRole: parameter("IdentityLinkExecutionRoleArn",
        `^arn:aws:iam::${account}:role/${identityLinkExecutionRoleName}$`,
        "Exact execution role ARN from the identity link runtime stack"),
      coreExecutionRole: parameter("CustomerCoreIdentityLinkExecutionRoleArn", taskRoleArn,
        "Exact execution role ARN from the Customer Core access or service stack"),
      serverTls: tls("IdentityLinkTlsMaterialArn", identityLinkTlsName),
      serverVersion: identityLinkVersion("IdentityLinkTlsVersionId"),
      coreTls: tls("CustomerCoreIdentityLinkTlsMaterialArn", customerCoreIdentityLinkTlsName),
      coreVersion: identityLinkVersion("CustomerCoreIdentityLinkTlsVersionId"),
    } : undefined;
    new CfnRule(this, "DistinctNetworkInputs", { assertions: [
      { assert: Fn.conditionNot(Fn.conditionEquals(s3Prefix, dynamoPrefix)),
        assertDescription: "Use the separate AWS-managed S3 and DynamoDB prefix lists" },
      ...[[envelope, pseudonym], [envelope, vault], [pseudonym, vault]].map(([left, right]) => ({
        assert: Fn.conditionNot(Fn.conditionEquals(left, right)),
        assertDescription: "Claim envelope, pseudonym and credential Vault keys must differ",
      })),
      ...(refreshKey ? [envelope, pseudonym, vault].map(other => ({
        assert: Fn.conditionNot(Fn.conditionEquals(refreshKey, other)),
        assertDescription: "Customer refresh key must differ from Claim and Vault keys",
      })) : []),
      ...(registration ? [
        ...[envelope, pseudonym, vault, refreshKey!].flatMap(other =>
          [registration.transferKey, registration.pseudonymKey].map(registrationKey => ({
            assert: Fn.conditionNot(Fn.conditionEquals(registrationKey, other)),
            assertDescription: "Credential transfer and pseudonym keys must differ from existing operational keys",
          }))),
        { assert: Fn.conditionNot(Fn.conditionEquals(registration.transferKey, registration.pseudonymKey)),
          assertDescription: "Credential transfer and pseudonym keys must differ" },
      ] : []),
    ] });
    const inferenceRole = managedInference ? `arn:aws:iam::${account}:role/${customerChatInferenceExecutionRole}` : undefined;
    if (coreRole && (registration || inferenceRole)) {
      const otherRoles = [...(registration ? [registration.role] : []), ...(inferenceRole ? [inferenceRole] : [])];
      new CfnRule(this, "DistinctCustomerCoreRole", { assertions: otherRoles.map(other => ({
        assert: Fn.conditionNot(Fn.conditionEquals(coreRole, other)),
        assertDescription: "Customer Core business role must differ from registration and inference roles",
      })) });
    }
    if (admin) {
      const otherRoles = [
        ...(registration ? [registration.role] : []),
        ...(inferenceRole ? [inferenceRole] : []),
        ...(coreRole ? [coreRole] : []),
      ];
      const distinct = adminRoles.flatMap((role, index) =>
        [...adminRoles.slice(index + 1), ...otherRoles].map(other => ({
          assert: Fn.conditionNot(Fn.conditionEquals(role, other)),
          assertDescription: "Administrator endpoint role ARNs must match separate reviewed tasks",
        })));
      new CfnRule(this, "DistinctAdminRoles", { assertions: distinct });
    }
    if (identityLink) {
      const linkRoles = [identityLink.taskRole, identityLink.executionRole, identityLink.coreExecutionRole];
      const existingRoles = [coreRole!, ...adminRoles, ...(registration ? [registration.role] : []),
        ...(inferenceRole ? [inferenceRole] : [])];
      new CfnRule(this, "DistinctIdentityLinkRoles", {
        assertions: linkRoles.flatMap((role, index) => [...linkRoles.slice(index + 1), ...existingRoles]
          .filter(other => role !== identityLink.taskRole || other !== inferenceRole)
          .map(other => ({
            assert: Fn.conditionNot(Fn.conditionEquals(role, other)),
            assertDescription: "Identity link roles must be distinct from other private service roles",
          }))),
      });
    }
    const isolated: ec2.SubnetConfiguration = { name: "isolated", subnetType: ec2.SubnetType.PRIVATE_ISOLATED, cidrMask: 26 };
    const vpc = new ec2.Vpc(this, "Vpc", {
      ipAddresses: ec2.IpAddresses.cidr("10.45.0.0/24"),
      availabilityZones: this.availabilityZones,
      natGateways: cognitoAccess ? 1 : 0,
      enableDnsSupport: true,
      enableDnsHostnames: true,
      subnetConfiguration: cognitoAccess ? [
        isolated,
        { name: "nat", subnetType: ec2.SubnetType.PUBLIC, cidrMask: 27, mapPublicIpOnLaunch: false },
        { name: "business", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS, cidrMask: 27 },
      ] : [isolated],
    });
    if (this.node.tryGetContext("includeCustomerWebIngress") === "true") {
      addCustomerIngressSubnets(this, vpc);
    }
    const privateSubnet = { subnetType: ec2.SubnetType.PRIVATE_ISOLATED };
    const gatewaySubnets: ec2.SubnetSelection[] = [privateSubnet];
    if (cognitoAccess) gatewaySubnets.push({ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS });
    const group = (name: string, description: string) => {
      const resource = new ec2.CfnSecurityGroup(this, name, {
        vpcId: vpc.vpcId, groupDescription: description,
        // Inhibit EC2's default wildcard egress while keeping peer rules separate.
        securityGroupEgress: [{ ipProtocol: "icmp", fromPort: 252, toPort: 86,
          cidrIp: "255.255.255.255/32", description: "Suppress default wildcard egress" }],
      });
      return ec2.SecurityGroup.fromSecurityGroupId(this, `${name}Rules`, resource.attrGroupId, {
        allowAllOutbound: false, mutable: true,
      });
    };
    const business = group("BusinessApi", "Private Business API client for the AI intake service");
    const maintenance = group("Maintenance", "Isolated AI claim expiry sweep and approved AWS metadata probes");
    const endpoints = group("Endpoints", "Private AWS APIs for the AI claim trial");
    const inferenceEndpoints = managedInference
      ? group("CustomerChatInferenceEndpoints", "Private inference startup APIs for image, TLS and logs") : undefined;
    const identityLinkSts = identityLink
      ? group("IdentityLinkSts", "Private regional STS for the identity link task") : undefined;
    const connectEndpoints = (client: ec2.ISecurityGroup) => {
      client.addEgressRule(endpoints, ec2.Port.tcp(443), "Private AWS API traffic");
      endpoints.addIngressRule(client, ec2.Port.tcp(443), "Specific trial task group");
      client.addEgressRule(ec2.Peer.prefixList(s3Prefix), ec2.Port.tcp(443), "Private ECR image layer route");
    };
    for (const client of [business, maintenance]) {
      connectEndpoints(client);
      client.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
    }
    if (includeCustomerProxy) {
      const customerProxy = group("CustomerProxy", "Customer web private proxy");
      connectEndpoints(customerProxy);
      new CfnOutput(this, "CustomerProxySecurityGroupId", { value: customerProxy.securityGroupId });
    }

    if (cognitoAccess) {
      business.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "AWS Cognito regional public HTTPS via NAT");
      new CfnOutput(this, "BusinessSubnetId", { value: vpc.privateSubnets[0].subnetId });
    }

    if (admin) {
      const adminWeb = group("AdminWeb", "Private administrator web proxy");
      const adminApi = group("AdminApi", "Private administrator BFF");
      connectEndpoints(adminWeb);
      connectEndpoints(adminApi);
      adminWeb.addEgressRule(adminApi, ec2.Port.tcp(adminPort), "Private administrator API only");
      adminApi.addIngressRule(adminWeb, ec2.Port.tcp(adminPort), "Only the private administrator web proxy");
      adminApi.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
      adminApi.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "Reviewed Cognito public HTTPS via NAT");
      new CfnOutput(this, "AdminWebSecurityGroupId", { value: adminWeb.securityGroupId });
      new CfnOutput(this, "AdminApiSecurityGroupId", { value: adminApi.securityGroupId });
    }

    if (coreEnabled) {
      const core = group("CustomerCore", "Private customer Core Business API");
      connectEndpoints(core);
      core.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
      core.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "Cognito public HTTPS via the reviewed NAT route");
      new CfnOutput(this, "CustomerCoreApiSecurityGroupId", { value: core.securityGroupId });
      if (chat) {
        const gateway = group("CustomerChatGateway", "Private customer chat Gateway with role-free inference uplink");
        connectEndpoints(gateway);
        gateway.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
        core.addEgressRule(gateway, ec2.Port.tcp(customerChatGatewayPort), "Private chat Gateway mTLS");
        gateway.addIngressRule(core, ec2.Port.tcp(customerChatGatewayPort), "Only Customer Core over mTLS");
        if (staticInference) {
          new ec2.CfnSecurityGroupEgress(this, "ChatToReviewedInferenceHost", {
            groupId: gateway.securityGroupId, cidrIp: Fn.join("", [staticInference.hostIp, "/32"]),
            ipProtocol: "tcp", fromPort: customerChatInferencePort, toPort: customerChatInferencePort,
            description: "Only the reviewed private inference host relay",
          });
          new ec2.CfnSecurityGroupIngress(this, "ChatInferenceFromGateway", {
            groupId: staticInference.hostGroup, sourceSecurityGroupId: gateway.securityGroupId,
            ipProtocol: "tcp", fromPort: customerChatInferencePort, toPort: customerChatInferencePort,
            description: "Only the private chat Gateway mTLS client",
          });
          new route53.CfnRecordSet(this, "ChatInferenceAddress", {
            hostedZoneId: staticInference.zone, name: `${customerChatInferenceLabel}.${customerChatNamespace}.`,
            type: "A", ttl: "10", resourceRecords: [staticInference.hostIp],
          });
        }
        if (inferenceEndpoints) {
          const inference = group("CustomerChatInference", "Role-free private customer Ollama inference");
          gateway.addEgressRule(inference, ec2.Port.tcp(customerChatInferencePort), "Private inference mTLS");
          inference.addIngressRule(gateway, ec2.Port.tcp(customerChatInferencePort), "Only the private chat Gateway");
          inference.addEgressRule(inferenceEndpoints, ec2.Port.tcp(443), "Private image, TLS and logs startup APIs");
          inferenceEndpoints.addIngressRule(inference, ec2.Port.tcp(443), "Only the private inference group");
          inference.addEgressRule(ec2.Peer.prefixList(s3Prefix), ec2.Port.tcp(443), "Private ECR image layer route");
          new CfnOutput(this, "CustomerChatInferenceSecurityGroupId", { value: inference.securityGroupId });
        }
        new CfnOutput(this, "CustomerChatGatewaySecurityGroupId", { value: gateway.securityGroupId });
      }
      if (registration) {
        const service = group("CredentialRegistration", "Isolated private credential registration listener");
        connectEndpoints(service);
        service.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
        core.addEgressRule(service, ec2.Port.tcp(credentialRegistrationPort), "Private credential registration mTLS");
        service.addIngressRule(core, ec2.Port.tcp(credentialRegistrationPort), "Only Customer Core over mTLS");
        new CfnOutput(this, "CredentialRegistrationSecurityGroupId", { value: service.securityGroupId });
      }
      if (identityLink && identityLinkSts) {
        const service = group("IdentityLink", "Isolated private identity link listener");
        connectEndpoints(service);
        service.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
        service.addEgressRule(identityLinkSts, ec2.Port.tcp(443), "Private regional STS identity check");
        identityLinkSts.addIngressRule(service, ec2.Port.tcp(443), "Only the identity link task");
        core.addEgressRule(service, ec2.Port.tcp(identityLinkPort), "Private identity link mTLS");
        service.addIngressRule(core, ec2.Port.tcp(identityLinkPort), "Only Customer Core over mTLS");
        new CfnOutput(this, "IdentityLinkSecurityGroupId", { value: service.securityGroupId });
      }
    }

    if (workerEgress || workerAwsOnly) {
      const workerSubnet = workerEgress ? addClaimWorkerSubnet(this, vpc, cognitoAccess) : vpc.isolatedSubnets[0];
      const worker = group("ClaimWorker", "Dedicated external AI claim Worker");
      connectEndpoints(worker);
      worker.addEgressRule(ec2.Peer.prefixList(dynamoPrefix), ec2.Port.tcp(443), "Private DynamoDB route");
      if (workerEgress) {
        worker.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "Reviewed external AI provider HTTPS via NAT");
        gatewaySubnets.push({ subnets: [workerSubnet] });
      }
      new CfnOutput(this, "ClaimWorkerSubnetId", { value: workerSubnet.subnetId });
      new CfnOutput(this, "ClaimWorkerSecurityGroupId", { value: worker.securityGroupId });
    }

    // Dedicated task roles must not inherit the wider account-scoped endpoint statements.
    const restrictedRoles = [...adminRoles, ...(identityLink ? [identityLink.taskRole, identityLink.executionRole] : [])];
    const shared = (conditions: Record<string, object>) => restrictedRoles.length
      ? { ...conditions, ArnNotEquals: { "aws:PrincipalArn": restrictedRoles } } : conditions;
    const adminEquals = { "aws:PrincipalAccount": account, "aws:RequestedRegion": region };
    const allowRole = (role: string, actions: string[], resource: string,
      conditions: Record<string, object> = { StringEquals: adminEquals }) =>
      new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions, resources: [resource],
        conditions: { ...conditions, ArnEquals: { "aws:PrincipalArn": role } },
      });
    const adminStartup = admin ? [
      { role: admin.apiExecution, ...adminExecutionPermissions("bff", account, region) },
      { role: admin.webExecution, ...adminExecutionPermissions("web", account, region) },
    ] : [];
    const adminRefresh = admin ? adminRefreshPermissions(admin.refreshKey, adminEquals, true) : undefined;
    const coreEquals = { "aws:PrincipalAccount": account, "aws:RequestedRegion": region };
    const allow = (actions: string[], resources: string[]) => new iam.PolicyStatement({
      principals: [new iam.AnyPrincipal()], actions, resources,
      conditions: shared({ StringEquals: { "aws:PrincipalAccount": account } }),
    });
    const allowRegistration = (actions: string[], resources: string[], conditions: Record<string, object> = {}) =>
      new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions, resources,
        conditions: { ...conditions, StringEquals: { ...conditions.StringEquals,
          "aws:PrincipalAccount": account, "aws:PrincipalArn": registration!.role } },
      });
    const allowInference = (actions: string[], resources: string[], extra: Record<string, string> = {}) =>
      new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions, resources,
        conditions: { StringEquals: { "aws:PrincipalAccount": account, ...extra,
          "aws:PrincipalArn": `arn:aws:iam::${account}:role/${customerChatInferenceExecutionRole}` } },
      });
    const endpoint = (name: string, service: ec2.InterfaceVpcEndpointService, policy: iam.PolicyStatement[],
      inferenceStartup = false) => {
      const result = vpc.addInterfaceEndpoint(name, {
        service, open: false, privateDnsEnabled: true, subnets: privateSubnet,
        securityGroups: [endpoints, ...(inferenceStartup && inferenceEndpoints ? [inferenceEndpoints] : [])],
      });
      for (const item of policy) result.addToPolicy(item);
    };
    if (identityLink && identityLinkSts) {
      const sts = vpc.addInterfaceEndpoint("IdentityLinkStsEndpoint", {
        service: ec2.InterfaceVpcEndpointAwsService.STS, open: false, privateDnsEnabled: true,
        subnets: privateSubnet, securityGroups: [identityLinkSts],
      });
      sts.addToPolicy(allowRole(identityLink.taskRole, ["sts:GetCallerIdentity"], "*"));
    }
    const names = ["foodtech/ai-gateway", "foodtech/business-api"];
    if (includeCustomerProxy) names.push(customerWebRepositoryName);
    if (registration) names.push(credentialRegistrationRepository);
    const repositories = names.map(name => `arn:aws:ecr:${region}:${account}:repository/${name}`);
    const pull = allow(["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], repositories);
    const inferencePull = managedInference ? [allowInference(
      ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      [`arn:aws:ecr:${region}:${account}:repository/${customerChatModelRepository}`],
    )] : [];
    const adminPull = adminStartup.map(({ role, pull }) => allowRole(role, pull.actions, pull.resource));
    const identityLinkPull = identityLink ? [allowRole(identityLink.executionRole,
      ["ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"],
      `arn:aws:ecr:${region}:${account}:repository/foodtech/business-api`)] : [];
    endpoint("EcrApi", ec2.InterfaceVpcEndpointAwsService.ECR, [
      allow(["ecr:GetAuthorizationToken"], ["*"]), pull, ...inferencePull, ...adminPull,
      ...adminStartup.map(({ role, token }) => allowRole(role, token.actions, token.resource)),
      ...identityLinkPull,
      ...(identityLink ? [allowRole(identityLink.executionRole, ["ecr:GetAuthorizationToken"], "*")] : []),
    ], true);
    endpoint("EcrDocker", ec2.InterfaceVpcEndpointAwsService.ECR_DOCKER,
      [pull, ...inferencePull, ...adminPull, ...identityLinkPull], true);
    const streams = [
      "aiclaimintake:log-stream:app/App/*", "ai-claim-sweep:log-stream:sweep/claims/*",
      "ai-claim-worker:log-stream:worker/claim/*",
      "claim-business-api:log-stream:app/business/*",
    ].map(path => `arn:aws:logs:${region}:${account}:log-group:/foodtech/dev/${path}`);
    if (includeCustomerProxy) {
      streams.push(`arn:aws:logs:${region}:${account}:log-group:${customerWebLogGroupName}:log-stream:app/web/*`);
    }
    if (coreEnabled) {
      streams.push(`arn:aws:logs:${region}:${account}:log-group:${customerCoreLogGroup}:log-stream:app/core/*`);
    }
    if (registration) {
      streams.push(`arn:aws:logs:${region}:${account}:log-group:${credentialRegistrationLogGroup}:log-stream:app/registration/*`);
    }
    if (chat) {
      streams.push(`arn:aws:logs:${region}:${account}:log-group:${customerChatGatewayLogGroup}:log-stream:chat/gateway/*`);
    }
    endpoint("Logs", ec2.InterfaceVpcEndpointAwsService.CLOUDWATCH_LOGS, [
      allow(["logs:CreateLogStream", "logs:PutLogEvents"], streams),
      ...adminStartup.map(({ role, logs }) => allowRole(role, logs.actions, logs.resource)),
      ...(identityLink ? [allowRole(identityLink.executionRole, ["logs:CreateLogStream", "logs:PutLogEvents"],
        `arn:aws:logs:${region}:${account}:log-group:/foodtech/dev/identity-link:log-stream:app/identity-link/*`)] : []),
      ...(managedInference ? [allowInference(["logs:CreateLogStream", "logs:PutLogEvents"],
        customerChatInferenceLogStreams.map(stream =>
          `arn:aws:logs:${region}:${account}:log-group:${customerChatInferenceLogGroup}:log-stream:${stream}`))] : []),
    ], true);
    endpoint("Secrets", ec2.InterfaceVpcEndpointAwsService.SECRETS_MANAGER, [
      allow(["secretsmanager:GetSecretValue"], [
        intakeTls, businessTls, ...(registration ? [registration.serverTls, registration.coreTls] : []),
      ]),
      ...(chat ? [chat.core, chat.gateway, chat.relayClient].map(bundle => new iam.PolicyStatement({
        principals: [new iam.AnyPrincipal()], actions: ["secretsmanager:GetSecretValue"], resources: [bundle.secret],
        conditions: shared({ StringEquals: { "aws:PrincipalAccount": account, "secretsmanager:VersionId": bundle.version } }),
      })) : []),
      ...(identityLink ? [
        allowRole(identityLink.executionRole, ["secretsmanager:GetSecretValue"], identityLink.serverTls, {
          StringEquals: { ...coreEquals, "secretsmanager:VersionId": identityLink.serverVersion },
        }),
        allowRole(identityLink.coreExecutionRole, ["secretsmanager:GetSecretValue"], identityLink.coreTls, {
          StringEquals: { ...coreEquals, "secretsmanager:VersionId": identityLink.coreVersion },
        }),
      ] : []),
      ...(managedInference ? [allowInference(["secretsmanager:GetSecretValue"], [managedInference.secret],
        { "secretsmanager:VersionId": managedInference.version })] : []),
    ], true);
    endpoint("Kms", ec2.InterfaceVpcEndpointAwsService.KMS, [
      allow(["kms:GenerateMac"], [pseudonym]),
      allow(["kms:GenerateDataKey", "kms:Decrypt"], [envelope]),
      allow(["kms:Decrypt"], [vault]),
      ...(admin && adminRefresh ? [allowRole(admin.api, adminRefresh.actions, adminRefresh.resource, adminRefresh.conditions)] : []),
      ...(refreshKey && coreRole ? [allowRole(coreRole, ["kms:GenerateDataKey", "kms:Decrypt"], refreshKey,
        customerCoreRefreshConditions(coreEquals, true))] : []),
      ...(registration ? [
        allowRegistration(["kms:GenerateDataKey"], [vault], {
          StringEquals: { "kms:EncryptionContext:purpose": "EXTERNAL_AI_CREDENTIAL",
            "kms:EncryptionContext:environment": stage },
        }),
        allowRegistration(["kms:GetPublicKey"], [registration.transferKey]),
        allowRegistration(["kms:Decrypt"], [registration.transferKey], {
          StringEquals: { "kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256" },
        }),
        allowRegistration(["kms:GenerateMac"], [registration.pseudonymKey]),
      ] : []),
    ]);
    endpoint("Sqs", ec2.InterfaceVpcEndpointAwsService.SQS, [
      allow(["sqs:SendMessage", "sqs:ReceiveMessage", "sqs:DeleteMessage"],
        [`arn:aws:sqs:${region}:${account}:foodtech-ai-claims-dev`]),
    ]);

    const s3 = vpc.addGatewayEndpoint("ImageLayers", {
      service: ec2.GatewayVpcEndpointAwsService.S3, subnets: gatewaySubnets,
    });
    s3.addToPolicy(new iam.PolicyStatement({
      principals: [new iam.AnyPrincipal()], actions: ["s3:GetObject"],
      resources: [`arn:aws:s3:::prod-${region}-starport-layer-bucket/*`],
    }));
    const dynamo = vpc.addGatewayEndpoint("ClaimTables", {
      service: ec2.GatewayVpcEndpointAwsService.DYNAMODB, subnets: gatewaySubnets,
    });
    const table = (name: string) => `arn:aws:dynamodb:${region}:${account}:table/foodtech-${name}-dev`;
    dynamo.addToPolicy(allow(
      ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem"],
      ["auth-sessions", "ai-execution-registry", "ai-claims"].map(table),
    ));
    dynamo.addToPolicy(allow(["dynamodb:GetItem"], [table("ai-credential-vault")]));
    if (identityLink) {
      for (const [action, restriction] of [
        ["dynamodb:GetItem", { StringEquals: { ...coreEquals, "dynamodb:Select": "SPECIFIC_ATTRIBUTES" },
          Null: { "dynamodb:EnclosingOperation": "true" } }],
        ["dynamodb:UpdateItem", { StringEquals: { ...coreEquals, "dynamodb:EnclosingOperation": "TransactWriteItems" },
          StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } }],
      ] as const) {
        dynamo.addToPolicy(new iam.PolicyStatement({
          principals: [new iam.AnyPrincipal()], actions: [action], resources: identityLinkTables.map(table),
          conditions: {
            ...restriction,
            Null: { ...("Null" in restriction ? restriction.Null : {}), "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false" },
            ArnEquals: { "aws:PrincipalArn": identityLink.taskRole },
          },
        }));
      }
    }
    if (registration) {
      dynamo.addToPolicy(allowRegistration(["dynamodb:PutItem"], [table("ai-credential-vault")], {
        StringEquals: { "dynamodb:EnclosingOperation": "TransactWriteItems" },
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["CREDENTIAL#*"] },
        Null: { "dynamodb:LeadingKeys": "false" },
      }));
    }
    if (cookingEnabled && coreRole) {
      const resource = `arn:aws:dynamodb:${region}:${account}:table/${customerCoreCookingTable}`;
      for (const { actions, keys, operation } of [
        ...customerCoreCookingPermissions, ...(combiFileEnabled ? customerCoreCombiFilePermissions : []),
      ]) {
        dynamo.addToPolicy(allowRole(coreRole, actions, resource,
          customerCoreKeyConditions(customerCoreEndpointKeys(keys), coreEquals, operation)));
      }
    }
    dynamo.addToPolicy(allow(["dynamodb:Query"], [`${table("ai-claims")}/index/claim-expiry`]));
    if (coreRole) {
      dynamo.addToPolicy(allowRole(coreRole, ["dynamodb:GetItem"],
        `arn:aws:dynamodb:${region}:${account}:table/${customerCoreTierTable}`,
        customerCoreKeyConditions(customerCoreTierEndpointKeys, coreEquals)));
      dynamo.addToPolicy(allowRole(coreRole, ["dynamodb:UpdateItem"],
        `arn:aws:dynamodb:${region}:${account}:table/${customerCoreTierTable}`,
        customerCoreTierSubmissionConditions(coreEquals, true)));
    }

    if (admin) {
      for (const { actions, resource, conditions } of adminDynamoPermissions(account, region, adminEquals, true)) {
        dynamo.addToPolicy(allowRole(admin.api, actions, resource, conditions));
      }
    }

    const cluster = new ecs.CfnCluster(this, "Cluster", {
      clusterName: "foodtech-ai-claim-private-dev", clusterSettings: [{ name: "containerInsights", value: "disabled" }],
    });
    const outputs = {
      VpcId: vpc.vpcId, IntakeSubnetId: vpc.isolatedSubnets[0].subnetId, ClusterArn: cluster.attrArn,
      BusinessApiSecurityGroupId: business.securityGroupId, EndpointSecurityGroupId: endpoints.securityGroupId,
      MaintenanceSecurityGroupId: maintenance.securityGroupId,
      S3GatewayPrefixListId: s3Prefix, DynamoDbGatewayPrefixListId: dynamoPrefix,
    };
    for (const [name, value] of Object.entries(outputs)) new CfnOutput(this, name, { value });
    this.templateOptions.description = "Isolated development VPC for external AI claim intake and expiry verification";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" } };
  }
}
