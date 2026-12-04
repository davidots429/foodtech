import { CfnOutput, RemovalPolicy, Stack, StackProps } from "aws-cdk-lib";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as iam from "aws-cdk-lib/aws-iam";
import * as logs from "aws-cdk-lib/aws-logs";
import { Construct } from "constructs";
import { createHash } from "node:crypto";
import { syntheticVerificationMetadataReader, verificationRoleName, verificationScope } from "./s3-recovery-verification-scope.js";

/** Manual verifier only. Never invokes ECS and never grants publication or mutation. */
export class S3RecoveryVerificationStack extends Stack {
  constructor(parent: Construct, id: string, props: StackProps, stage: string) {
    super(parent, id, props);
    const scope = verificationScope(this, stage);
    const { account, region, keys } = scope;
    const mode = this.node.tryGetContext("s3RecoveryVerificationMode") ?? "common";
    if (mode !== "common" && mode !== "synthetic-s3-only") {
      throw new Error("Unknown S3 recovery verification mode");
    }
    const syntheticS3Only = mode === "synthetic-s3-only";
    if (syntheticS3Only && (!scope.synthetic || scope.maxSteps < 5 || scope.maxSteps > 10)) {
      throw new Error("S3-only mode requires an explicit bounded synthetic fixture");
    }
    const verificationImage = this.node.tryGetContext("s3RecoveryVerificationImageUri");
    const imagePattern = new RegExp(`^${account}\\.dkr\\.ecr\\.${region}\\.amazonaws\\.com/foodtech/maintenance-dev@sha256:[a-f0-9]{64}$`);
    if (typeof verificationImage !== "string" || !imagePattern.test(verificationImage)) {
      throw new Error("S3 recovery verification requires the reviewed maintenance image digest");
    }
    const regionCondition = { "aws:RequestedRegion": region };
    const bucketOwner = { ...regionCondition, "s3:ResourceAccount": account };
    const buckets = [scope.sourceBucketArn, scope.restoredBucketArn];
    const objects = [scope.sourceObjectArn, scope.restoredObjectArn];
    const restoredTables = Object.values(scope.tables).map(table => table.restored_arn);
    const receipt = syntheticVerificationMetadataReader(this, account, scope.fixtureRun);
    if (receipt) {
      const actions = ["s3:GetBucketLocation", "s3:GetBucketVersioning", "s3:ListBucketVersions"];
      const policy = new iam.ManagedPolicy(this, "ReceiptMetadataBoundary", { statements: [
        new iam.PolicyStatement({ sid: "ReadOnlyFixtureBucketMetadata", actions, resources: buckets,
          conditions: { StringEquals: bucketOwner } }),
        new iam.PolicyStatement({ sid: "DenyOtherBuckets", effect: iam.Effect.DENY, actions, notResources: buckets }),
        new iam.PolicyStatement({ sid: "DenyEveryOtherOperation", effect: iam.Effect.DENY, notActions: actions,
          resources: ["*"] }),
      ] });
      const role = new iam.Role(this, "ReceiptMetadataRole", { roleName: receipt.roleName,
        assumedBy: new iam.ArnPrincipal(receipt.operator), permissionsBoundary: policy, managedPolicies: [policy] });
      new CfnOutput(this, "SyntheticReceiptMetadataRoleArn", { value: role.roleArn });
    }
    // IAM Policy Autopilot SDK baseline, reduced to the verifier's read path.
    const statements: iam.PolicyStatementProps[] = [
      { sid: "ReadReviewedBucketVersioning", actions: ["s3:GetBucketVersioning"], resources: buckets,
        conditions: { StringEquals: bucketOwner } },
      { sid: scope.synthetic ? "ListWholeSyntheticInventory" : "ListExactReviewedPrefix",
        actions: ["s3:ListBucketVersions"], resources: buckets,
        conditions: { StringEquals: scope.synthetic ? bucketOwner : { ...bucketOwner, "s3:prefix": scope.prefix } } },
      { sid: "ReadOnlyVersionedObjects", actions: ["s3:GetObjectVersion"], resources: objects,
        conditions: { StringEquals: bucketOwner } },
      ...(!syntheticS3Only ? [{ sid: "DescribeReviewedRestores", actions: ["dynamodb:DescribeTable"],
        resources: restoredTables, conditions: { StringEquals: regionCondition } }] : []),
      { sid: "ReadThisBucketJournal", actions: ["dynamodb:GetItem", "dynamodb:Query"], resources: [scope.progress],
        conditions: { StringEquals: regionCondition,
          "ForAllValues:StringEquals": { "dynamodb:LeadingKeys": [scope.journalPk] },
          Null: { "dynamodb:LeadingKeys": "false" } } },
      { sid: "DecryptReviewedReplayMappings", actions: ["kms:Decrypt"], resources: [keys.mapping],
        conditions: { StringEquals: { ...regionCondition,
          "kms:EncryptionContext:purpose": "S3_RECOVERY_MAPPING",
          "kms:EncryptionContext:attempt_id": scope.attemptId,
          "kms:EncryptionContext:plan_digest": scope.planDigest,
          "kms:EncryptionContext:journal": scope.progress },
          Null: { "kms:EncryptionContext:index": "false", "kms:ViaService": "true" } } },
      ...(keys.progress ? [{ sid: "DecryptProgressStorageViaDynamoDb", actions: ["kms:Decrypt"], resources: [keys.progress],
        conditions: { StringEquals: { ...regionCondition, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
          "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
          "kms:EncryptionContext:aws:dynamodb:tableName": scope.journalName } } }] : []),
      { sid: "ReadOwnIdentity", actions: ["sts:GetCallerIdentity"], resources: ["*"],
        conditions: { StringEquals: regionCondition } },
    ];
    for (const [index, key] of [keys.source, keys.restored].entries()) {
      statements.push({ sid: index === 0 ? "DecryptSourceVersionViaS3" : "DecryptRestoredVersionViaS3",
        actions: ["kms:Decrypt"], resources: [key],
        conditions: { StringEquals: { ...regionCondition, "kms:ViaService": `s3.${region}.amazonaws.com` },
          StringLike: { "kms:EncryptionContext:aws:s3:arn": [buckets[index], objects[index]] } } });
    }
    if (!syntheticS3Only && scope.fixtureScans.length) statements.push({ sid: "ScanOnlyDedicatedSyntheticTables",
      actions: ["dynamodb:Scan"], resources: scope.fixtureScans, conditions: { StringEquals: regionCondition } });
    if (syntheticS3Only) {
      const readActions = ["dynamodb:GetItem", "dynamodb:Query"];
      statements.push(
        { sid: "DenyReadsOutsideSyntheticJournal", effect: iam.Effect.DENY,
          actions: readActions, notResources: [scope.progress] },
        { sid: "DenyOtherSyntheticJournalPartitions", effect: iam.Effect.DENY,
          actions: readActions, resources: [scope.progress],
          conditions: { "ForAnyValue:StringNotEquals": { "dynamodb:LeadingKeys": [scope.journalPk] } } },
        { sid: "DenyUnkeyedSyntheticJournalReads", effect: iam.Effect.DENY,
          actions: readActions, resources: [scope.progress],
          conditions: { Null: { "dynamodb:LeadingKeys": "true" } } },
      );
    }
    // A resource policy granting a role session directly cannot override this explicit mutation deny.
    statements.push({ sid: "DenyEverythingExceptVerificationOperations", effect: iam.Effect.DENY,
      notActions: [...new Set(statements.filter(statement => statement.effect !== iam.Effect.DENY)
        .flatMap(statement => statement.actions ?? []))], resources: ["*"] });
    const boundary = new iam.ManagedPolicy(this, "VerifierReadBoundary", {
      statements: statements.map(statement => new iam.PolicyStatement(statement)),
    });
    const trust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", { conditions: {
      StringEquals: { "aws:SourceAccount": account }, ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
    } });
    const verifier = new iam.Role(this, "VerifierRole", { roleName: verificationRoleName, assumedBy: trust(),
      managedPolicies: [boundary], permissionsBoundary: boundary });
    const group = new logs.LogGroup(this, "VerifierLogs", { logGroupName: "/foodtech/dev/s3-recovery-verification",
      retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN });
    const executionBoundary = new iam.ManagedPolicy(this, "ExecutionBoundary", { statements: [
      new iam.PolicyStatement({ actions: ["ecr:GetAuthorizationToken"], resources: ["*"],
        conditions: { StringEquals: regionCondition } }),
      new iam.PolicyStatement({ actions: ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer", "ecr:BatchCheckLayerAvailability"],
        resources: [`arn:aws:ecr:${region}:${account}:repository/foodtech/maintenance-dev`],
        conditions: { StringEquals: regionCondition } }),
      new iam.PolicyStatement({ actions: ["logs:CreateLogStream", "logs:PutLogEvents"], resources: [`${group.logGroupArn}`],
        conditions: { StringEquals: regionCondition } }),
    ] });
    const execution = new iam.Role(this, "VerifierExecution", { assumedBy: trust(),
      managedPolicies: [executionBoundary], permissionsBoundary: executionBoundary });
    const manifestDigest = createHash("sha256").update(scope.manifest).digest("hex");
    const environment = {
      FOODTECH_S3_VERIFY_ENABLED: "true",
      FOODTECH_S3_VERIFY_MANIFEST: scope.manifest,
      FOODTECH_S3_VERIFY_MANIFEST_SHA256: manifestDigest,
      FOODTECH_S3_VERIFY_MAX_BYTES: String(scope.maxBytes),
    };
    const task = new ecs.CfnTaskDefinition(this, "VerifierTask", {
      family: "foodtech-s3-recovery-verify-dev", requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: verifier.roleArn, executionRoleArn: execution.roleArn,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{ name: "verifier", image: verificationImage, essential: true,
        user: "10001:10001", readonlyRootFilesystem: true, privileged: false, stopTimeout: 30,
        linuxParameters: { capabilities: { drop: ["ALL"] } },
        entryPoint: ["python", "-m", syntheticS3Only
          ? "foodtech_business_api.s3_recovery_synthetic_verification_worker"
          : "foodtech_business_api.s3_recovery_verification_worker"],
        environment: Object.entries(environment).map(([name, value]) => ({ name, value })),
        logConfiguration: { logDriver: "awslogs", options: {
          "awslogs-group": group.logGroupName, "awslogs-region": region, "awslogs-stream-prefix": "verifier",
        } },
      }],
    });
    new CfnOutput(this, "VerifierTaskDefinitionArn", { value: task.ref });
  }
}
