import { CfnOutput, CfnParameter, Fn, RemovalPolicy, Stack, StackProps, Token } from "aws-cdk-lib";
import * as ec2 from "aws-cdk-lib/aws-ec2";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";
import { reviewedS3RecoveryScope } from "./s3-recovery-access.js";
import { verificationScope } from "./s3-recovery-verification-scope.js";
import { deletionAuditObjectScope, deletionAuditPublisherRoleName } from "./deletion-audit-publisher-access.js";

/** Development network and image destination only; never starts a workload. */
export class RuntimeFoundationStack extends Stack {
  // The deployment parameter is authoritative. Do not resolve account AZs via
  // synth-time credentials, including inside downstream L2 constructs.
  override get availabilityZones(): string[] { return [Fn.ref("AvailabilityZone")]; }

  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    this.templateOptions.description = "Temporary development runtime network and image destination; explicit NAT selection, no workloads";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" },
      "com.aws.cloudformation.Context": { ref: [{ at: "infra/cdk/README.md", has: "Development runtime constraints and endpoint boundaries" }] } };
    if (Token.isUnresolved(this.account) || !/^\d{12}$/.test(this.account)) {
      throw new Error("runtime foundation requires an explicit verified CDK account");
    }
    if (this.node.tryGetContext("runtimeEgressMode") !== "nat") {
      throw new Error("runtimeEgressMode=nat is required: the NAT gateway incurs idle charges");
    }
    const repositoryMode = this.node.tryGetContext("runtimeImageRepositoryMode") ?? "create";
    if (repositoryMode !== "create" && repositoryMode !== "existing") {
      throw new Error("runtimeImageRepositoryMode must be create or existing");
    }
    const collectionMode = this.node.tryGetContext("runtimeCollectionMode") ?? "disabled";
    if (collectionMode !== "disabled" && collectionMode !== "private-rest-trial") {
      throw new Error("runtimeCollectionMode must be disabled or private-rest-trial");
    }
    if (collectionMode === "private-rest-trial" && (stage !== "dev" || this.region !== "ap-southeast-2")) {
      throw new Error("private REST collection networking requires the development project region");
    }
    const recoveryMode = this.node.tryGetContext("runtimeS3RecoveryMode") ?? "disabled";
    if (recoveryMode !== "disabled" && recoveryMode !== "isolated-replay" && recoveryMode !== "isolated-verify") {
      throw new Error("runtimeS3RecoveryMode must be disabled, isolated-replay or isolated-verify");
    }
    if (recoveryMode !== "disabled" && (stage !== "dev" || this.region !== "ap-southeast-2")) {
      throw new Error("S3 recovery networking requires the development project region");
    }
    const auditMode = this.node.tryGetContext("runtimeDeletionAuditMode") ?? "disabled";
    if (auditMode !== "disabled" && auditMode !== "private-resume") {
      throw new Error("runtimeDeletionAuditMode must be disabled or private-resume");
    }
    if (auditMode === "private-resume" && (stage !== "dev" || this.region !== "ap-southeast-2")) {
      throw new Error("deletion audit networking requires the development project region");
    }
    if (recoveryMode === "isolated-verify" && (collectionMode !== "disabled" || auditMode !== "disabled")) {
      throw new Error("S3 recovery verification networking cannot be combined with another workload");
    }
    const zone = new CfnParameter(this, "AvailabilityZone", {
      type: "AWS::EC2::AvailabilityZone::Name",
      description: "Reviewed ap-southeast-2 availability zone for the single-AZ development runtime",
      allowedPattern: "^ap-southeast-2[a-z]$",
    });
    const vpc = new ec2.Vpc(this, "RuntimeVpc", {
      vpcName: `foodtech-runtime-${stage}`,
      ipAddresses: ec2.IpAddresses.cidr("10.42.0.0/24"),
      availabilityZones: [zone.valueAsString], natGateways: 1,
      enableDnsSupport: true, enableDnsHostnames: true,
      subnetConfiguration: [
        { name: "egress", subnetType: ec2.SubnetType.PUBLIC, cidrMask: 27, mapPublicIpOnLaunch: false },
        { name: "tasks", subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS, cidrMask: 27 },
      ],
    });
    const tasks = new ec2.SecurityGroup(this, "TaskSecurityGroup", {
      vpc, description: "No inbound access; HTTPS egress for reviewed maintenance tasks",
      allowAllOutbound: false, allowAllIpv6Outbound: false,
    });
    // Port restriction only: this is not an AWS-hostname or provider allowlist.
    tasks.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "HTTPS via NAT or gateway endpoints");

    const dynamo = vpc.addGatewayEndpoint("DynamoDbEndpoint", {
      service: ec2.GatewayVpcEndpointAwsService.DYNAMODB,
      subnets: [{ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS }],
    });
    const tableNames = ["auth-sessions", "cooking-jobs", "data-flow", "ai-execution-registry",
      "ai-credential-vault", "identity-vault", "link-capsule", "deletion-registry", "deletion-progress", "tier-requests",
      "source-access"];
    const replayScope = recoveryMode === "isolated-replay" ? reviewedS3RecoveryScope(this) : undefined;
    if (replayScope?.synthetic && (collectionMode !== "disabled" || auditMode !== "disabled")) {
      throw new Error("Synthetic recovery replay networking cannot be combined with another workload");
    }
    // Endpoint resource policies are an additional boundary, not role grants.
    if (recoveryMode !== "isolated-verify" && !replayScope?.synthetic) dynamo.addToPolicy(new iam.PolicyStatement({
      principals: [new iam.AnyPrincipal()],
      // Runtime startup verifies table metadata before any workload processing.
      actions: ["dynamodb:DescribeTable", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:PutItem",
        "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:ConditionCheckItem"],
      resources: tableNames.flatMap(name => {
        const arn = this.formatArn({ service: "dynamodb", resource: "table", resourceName: `foodtech-${name}-${stage}` });
        return [arn, `${arn}/index/*`];
      }), conditions: { StringEquals: { "aws:PrincipalAccount": this.account } },
    }));
    (dynamo.node.defaultChild as ec2.CfnVPCEndpoint).addMetadata("com.aws.cloudformation.Context", {
      why: recoveryMode === "isolated-verify"
        ? "Restrict isolated checkpoint reads and restore metadata checks to one verifier"
        : "Permit runtime table verification and reviewed work through the private route without granting role permissions",
      must: ["Same-account named project tables only; no table administration", "Keep task IAM and principal-key restrictions independent"],
    });
    const s3 = vpc.addGatewayEndpoint("ImageLayerEndpoint", {
      service: ec2.GatewayVpcEndpointAwsService.S3,
      subnets: [{ subnetType: ec2.SubnetType.PRIVATE_WITH_EGRESS }],
    });
    // ECR image layer downloads use the regional ECR-owned S3 bucket.
    s3.addToPolicy(new iam.PolicyStatement({ principals: [new iam.AnyPrincipal()],
      actions: ["s3:GetObject"], resources: [`arn:${this.partition}:s3:::prod-${this.region}-starport-layer-bucket/*`] }));

    if (replayScope) {
      const { source, restored, prefix } = replayScope;
      const sourceBucket = `arn:aws:s3:::${source}`;
      const restoreBucket = `arn:aws:s3:::${restored}`;
      const ownership = {
        "aws:PrincipalArn": `arn:aws:iam::${this.account}:role/foodtech-s3-recovery-task-${stage}`,
        "aws:ResourceAccount": this.account,
      };
      if (replayScope.synthetic) dynamo.addToPolicy(new iam.PolicyStatement({
        sid: "ReplayOnlyDedicatedSyntheticJournal", principals: [new iam.AnyPrincipal()],
        actions: ["dynamodb:PutItem", "dynamodb:UpdateItem"], resources: [replayScope.journalArn],
        conditions: { StringEquals: { "aws:PrincipalArn": ownership["aws:PrincipalArn"] },
          StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
          "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [replayScope.journalPk] },
          Null: { "dynamodb:LeadingKeys": "false" } },
      }));
      const add = (sid: string, actions: string[], resources: string[], equals: Record<string, string> = ownership) =>
        s3.addToPolicy(new iam.PolicyStatement({
          sid, actions, resources, principals: [new iam.AnyPrincipal()], conditions: { StringEquals: equals },
        }));
      add("RecoveryVersioning", ["s3:GetBucketVersioning"], [sourceBucket, restoreBucket]);
      add("RecoveryListVersions", ["s3:ListBucketVersions"], [sourceBucket, restoreBucket],
          { ...ownership, "s3:prefix": prefix });
      add("RecoveryReadVersions", ["s3:GetObjectVersion"], [`${sourceBucket}/${prefix}*`, `${restoreBucket}/${prefix}*`]);
      add("RecoveryRestoreObjects", ["s3:PutObject", "s3:PutObjectTagging", "s3:DeleteObject"],
          [`${restoreBucket}/${prefix}*`]);
    }

    if (recoveryMode === "isolated-verify") {
      const scope = verificationScope(this, stage);
      const principal = { "aws:PrincipalArn": scope.taskRole };
      const bucketOwner = { ...principal, "aws:ResourceAccount": this.account };
      const reviewedBuckets = [scope.sourceBucketArn, scope.restoredBucketArn];
      const principals = [new iam.AnyPrincipal()];
      s3.addToPolicy(new iam.PolicyStatement({ sid: "VerifyBucketVersioning", principals,
        actions: ["s3:GetBucketVersioning"], resources: reviewedBuckets, conditions: { StringEquals: bucketOwner } }));
      s3.addToPolicy(new iam.PolicyStatement({ sid: "VerifyVersionList", principals,
        actions: ["s3:ListBucketVersions"], resources: reviewedBuckets,
        conditions: { StringEquals: scope.synthetic ? bucketOwner : { ...bucketOwner, "s3:prefix": scope.prefix } } }));
      s3.addToPolicy(new iam.PolicyStatement({ sid: "VerifyVersionReads", principals, actions: ["s3:GetObjectVersion"],
        resources: [scope.sourceObjectArn, scope.restoredObjectArn], conditions: { StringEquals: bucketOwner } }));
      dynamo.addToPolicy(new iam.PolicyStatement({ sid: "VerifyRestoreOrigin", principals,
        actions: ["dynamodb:DescribeTable"], resources: Object.values(scope.tables).map(table => table.restored_arn),
        conditions: { StringEquals: principal } }));
      if (scope.fixtureScans.length) dynamo.addToPolicy(new iam.PolicyStatement({ sid: "VerifyExactSyntheticContents",
        principals, actions: ["dynamodb:Scan"], resources: scope.fixtureScans, conditions: { StringEquals: principal } }));
      dynamo.addToPolicy(new iam.PolicyStatement({ sid: "VerifyBucketJournal", principals,
        actions: ["dynamodb:GetItem", "dynamodb:Query"], resources: [scope.progress],
        conditions: { StringEquals: principal, "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [scope.journalPk] },
          Null: { "dynamodb:LeadingKeys": "false" } } }));
    }

    if (auditMode === "private-resume") {
      const publisher = { "aws:PrincipalArn": `arn:aws:iam::${this.account}:role/${deletionAuditPublisherRoleName}` };
      const principals = [new iam.AnyPrincipal()];
      const table = `arn:aws:dynamodb:${this.region}:${this.account}:table/foodtech-audit-dispatch-dev`;
      dynamo.addToPolicy(new iam.PolicyStatement({
        sid: "DeletionAuditDispatch", principals,
        actions: ["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
        resources: [table],
        conditions: {
          StringEquals: publisher,
          "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": ["EVENT_AUDIT#DELETION#V1"] },
          Null: { "dynamodb:LeadingKeys": "false" },
        },
      }));
      const object = `arn:aws:s3:::foodtech-event-audit-${this.account}-dev/${deletionAuditObjectScope}`;
      const ownedObject = { ...publisher, "aws:ResourceAccount": this.account };
      s3.addToPolicy(new iam.PolicyStatement({
        sid: "DeletionAuditRead", principals, actions: ["s3:GetObject"], resources: [object],
        conditions: { StringEquals: ownedObject },
      }));
      s3.addToPolicy(new iam.PolicyStatement({
        sid: "DeletionAuditAppend", principals, actions: ["s3:PutObject"], resources: [object],
        conditions: { StringEquals: { ...ownedObject, "s3:if-none-match": "*", "s3:x-amz-server-side-encryption": "aws:kms" } },
      }));
    }

    if (collectionMode === "private-rest-trial") {
      const collector = new ec2.SecurityGroup(this, "CollectionTaskSecurityGroup", {
        vpc, description: "Private REST collector: HTTPS AWS egress and Mock-only 8443",
        allowAllOutbound: false, allowAllIpv6Outbound: false,
      });
      const mock = new ec2.SecurityGroup(this, "MockTaskSecurityGroup", {
        vpc, description: "Private REST Mock: 8443 only from collector, HTTPS AWS egress",
        allowAllOutbound: false, allowAllIpv6Outbound: false,
      });
      collector.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "AWS API and ECS agent HTTPS via NAT");
      mock.addEgressRule(ec2.Peer.anyIpv4(), ec2.Port.tcp(443), "ECS agent HTTPS via NAT");
      collector.addEgressRule(mock, ec2.Port.tcp(8443), "Only the private REST Mock");
      mock.addIngressRule(collector, ec2.Port.tcp(8443), "Only the private REST collector");
      // Keep the AWS-owned image-layer statement independent: its bucket does
      // not belong to this account. This is a boundary, not an IAM role grant.
      s3.addToPolicy(new iam.PolicyStatement({ principals: [new iam.AnyPrincipal()],
        actions: ["s3:PutObject"], resources: [`arn:aws:s3:::foodtech-ingestion-quarantine-${this.account}-dev/ingestion/*`],
        conditions: { StringEquals: { "aws:PrincipalArn": `arn:aws:iam::${this.account}:role/foodtech-collection-task-dev`,
          "aws:ResourceAccount": this.account, "s3:x-amz-server-side-encryption": "AES256" } },
      }));
      new CfnOutput(this, "CollectionTaskSecurityGroupId", { value: collector.securityGroupId });
      new CfnOutput(this, "MockTaskSecurityGroupId", { value: mock.securityGroupId });
    }

    const cluster = new ecs.Cluster(this, "RuntimeCluster", {
      vpc, clusterName: `foodtech-runtime-${stage}`,
      containerInsightsV2: ecs.ContainerInsights.DISABLED,
    });
    // Explicit existing mode references the retained image destination without
    // taking ownership, changing its policy/settings, or recreating its name.
    const repository = repositoryMode === "existing"
      ? ecr.Repository.fromRepositoryName(this, "RetainedMaintenanceImageRepository", `foodtech/maintenance-${stage}`)
      : new ecr.Repository(this, "MaintenanceImageRepository", {
      repositoryName: `foodtech/maintenance-${stage}`,
      encryption: ecr.RepositoryEncryption.AES_256,
      imageTagMutability: ecr.TagMutability.IMMUTABLE,
      imageScanOnPush: true, removalPolicy: RemovalPolicy.RETAIN,
      emptyOnDelete: false,
    });
    new CfnOutput(this, "VpcId", { value: vpc.vpcId });
    new CfnOutput(this, "ClusterArn", { value: cluster.clusterArn });
    new CfnOutput(this, "PrivateSubnetIds", { value: vpc.privateSubnets.map(subnet => subnet.subnetId).join(",") });
    new CfnOutput(this, "TaskSecurityGroupId", { value: tasks.securityGroupId });
    new CfnOutput(this, "ImageRepositoryArn", { value: repository.repositoryArn });
    new CfnOutput(this, "ImageRepositoryUri", { value: repository.repositoryUri });
    new CfnOutput(this, "DynamoDbEndpointId", { value: dynamo.vpcEndpointId });
    new CfnOutput(this, "ImageLayerEndpointId", { value: s3.vpcEndpointId });
  }
}
