import { App, ArnFormat, CfnCondition, CfnOutput, CfnParameter, CfnRule, Duration, Fn, RemovalPolicy, Stack, StackProps, Tags, Token } from "aws-cdk-lib";
import * as cognito from "aws-cdk-lib/aws-cognito";
import * as codebuild from "aws-cdk-lib/aws-codebuild";
import * as cloudwatch from "aws-cdk-lib/aws-cloudwatch";
import * as dynamodb from "aws-cdk-lib/aws-dynamodb";
import * as ecr from "aws-cdk-lib/aws-ecr";
import * as ecs from "aws-cdk-lib/aws-ecs";
import * as events from "aws-cdk-lib/aws-events";
import * as iam from "aws-cdk-lib/aws-iam";
import * as kms from "aws-cdk-lib/aws-kms";
import * as logs from "aws-cdk-lib/aws-logs";
import * as secretsmanager from "aws-cdk-lib/aws-secretsmanager";
import * as s3 from "aws-cdk-lib/aws-s3";
import * as sqs from "aws-cdk-lib/aws-sqs";
import { Construct } from "constructs";
import { WithdrawalIdentityAccessStack } from "./withdrawal-identity-access.js";
import { MaintenancePublishingStack } from "./maintenance-publishing.js";
import { RuntimeFoundationStack } from "./runtime-foundation.js";
import { WithdrawalIdentityProbeStack, identityWorkerLogs } from "./withdrawal-identity-probe.js";

import { StandardizationRuntimeStack, StandardizationExecutionAccessStack } from "./standardization-runtime.js";
import { S3RecoveryIsolationStack } from "./s3-recovery-isolation.js";
import { PromptObjectIndexStack } from "./prompt-object-index.js";
import { PromptStorageStack } from "./prompt-storage.js";
import { EventAuditStorageStack } from "./event-audit-storage.js";
import { DeletionAuditPublisherAccessStack } from "./deletion-audit-publisher-access.js";
import { DeletionAuditReceiptKeyStack } from "./deletion-audit-receipt-key.js";
import { DeletionAuditResumeTaskStack } from "./deletion-audit-resume-task.js";
import { S3RecoveryRuntimeStack } from "./s3-recovery-runtime.js";
import { S3RecoveryAccessStack } from "./s3-recovery-access.js";
import { S3RecoveryVerificationStack } from "./s3-recovery-verification.js";
import { SyntheticRestoreFixtureStack } from "./s3-recovery-synthetic-fixture.js";
import { BillingLedgerStorageStack } from "./billing-ledger-storage.js";
import { DeletionAuditDispatchStorageStack } from "./deletion-audit-dispatch-storage.js";
import { SourceGrantDeletionAccessStack } from "./source-grant-deletion-access.js";
import { RecipeSourceAccessStack, RecipeSourceCatalogStack } from "./recipe-source-access.js";
import { RecipeHistoryAccessStack } from "./recipe-history-access.js";
import { CombiRecipeReadAccessStack } from "./combi-read-access.js";
import { TonkatsuBusinessTaskRoleStack } from "./tonkatsu-business-task-role.js";
import { TonkatsuBusinessTaskStack } from "./tonkatsu-business-task.js";
import { TonkatsuGatewayTaskStack } from "./tonkatsu-gateway-task.js";
import { TonkatsuPrivateServicesStack } from "./tonkatsu-private-services.js";
import { TonkatsuPrivateProbeStack } from "./tonkatsu-private-probe.js";
import { TonkatsuPrivateNetworkStack } from "./tonkatsu-private-network.js";
import { TonkatsuInferenceTaskStack } from "./tonkatsu-inference-task.js";
import { TonkatsuGatewayTaskRoleStack } from "./tonkatsu-gateway-task-role.js";
import { TonkatsuRecipeAccessStack } from "./tonkatsu-access.js";
import { TonkatsuBrokerExecutionStack, TonkatsuBrokerTaskStack, TonkatsuBusinessExecutionStack, TonkatsuGatewayExecutionStack, TonkatsuInferenceExecutionStack } from "./tonkatsu-broker-task.js";
import { TonkatsuBrokerTlsStack, TonkatsuInferenceTlsStack, TonkatsuPeerTlsStack } from "./tonkatsu-broker-tls.js";
import { CombiExecutionReadAccessStack } from "./combi-execution-access.js";
import { CombiExecutionReadProbeStack } from "./combi-execution-probe.js";
import { SourceGrantRuntimeStack } from "./source-grant-runtime.js";
import { SourceAccessProofTaskStack } from "./source-access-proof-task.js";
import { AiClaimQueueStack } from "./ai-claim-queue.js";
import { aiClaimIntake } from "./ai-claim-intake.js";
import { AiClaimIntakeTaskStack } from "./ai-claim-intake-task.js";
import { CustomerWebRuntimeStack } from "./customer-web-runtime.js";
import { AdminPrivateTasksStack } from "./admin-private-tasks.js";
import { AdminPrivateServicesStack } from "./admin-private-services.js";
import { CustomerCoreRuntimeStack } from "./customer-core-runtime.js";
import { CustomerChatInferenceRuntimeStack } from "./customer-chat-inference-runtime.js";
import { CustomerChatRuntimeStack } from "./customer-chat-runtime.js";
import { CustomerChatTlsStack } from "./customer-chat-tls.js";
import { IdentityLinkTlsStack } from "./identity-link-tls.js";
import { IdentityLinkRuntimeStack } from "./identity-link-runtime.js";
import { CredentialRegistrationTlsStack } from "./credential-registration-tls.js";
import { CredentialRegistrationRuntimeStack } from "./credential-registration-runtime.js";
import { AiClaimBusinessNetworkStack } from "./ai-claim-business-network.js";
import { AiClaimBusinessTaskStack } from "./ai-claim-business-task.js";
import { AiClaimIntakeNetworkStack, AiClaimPrivateNamespaceStack } from "./ai-claim-intake-network.js";
import { AiClaimPrivateFoundationStack } from "./ai-claim-private-foundation.js";
import { AiClaimIntakeTlsStack, claimIntakeTlsName } from "./ai-claim-intake-tls.js";
import { CustomerWebIngressStack } from "./customer-web-ingress.js";
import { AiClaimWorkerTaskStack } from "./ai-claim-worker-task.js";
import { AiClaimSweepTaskStack } from "./ai-claim-sweep-task.js";
import { WithdrawalChatRecoveryTaskStack } from "./withdrawal-chat-recovery-task.js";
import { WithdrawalExpiryTaskStack } from "./withdrawal-expiry-task.js";
import { WithdrawalDueTaskStack } from "./withdrawal-due-task.js";
import { IdentityLinkAccessStack } from "./identity-link-access.js";
import { WithdrawalReservationTaskStack } from "./withdrawal-reservation-task.js";
import { CollectionPublishingStack } from "./collection-publishing.js";
import { TonkatsuBrokerPublishingStack, TonkatsuGatewayPublishingStack, TonkatsuOllamaPublishingStack, WithdrawalGatewayPublishingStack, AiClaimBusinessPublishingStack, CustomerWebPublishingStack, AdminWebPublishingStack, CredentialRegistrationPublishingStack } from "./tonkatsu-broker-publishing.js";

import { MockPublishingStack } from "./mock-publishing.js";
import { PrivateRestTrialStack } from "./private-rest-trial.js";
import { PrivateRestSecretsStack } from "./private-rest-secrets.js";
import { MealRefreshAccessStack, mealRefreshRuleName } from "./meal-refresh-access.js";
import { MealRefreshRuntimeStack, mealRefreshLogs } from "./meal-refresh-runtime.js";

const app = new App();
const stage = app.node.tryGetContext("stage") ?? "dev";
if (!/^[a-z0-9-]+$/.test(stage)) throw new Error("stage must be lowercase letters, numbers or hyphens");
const env = { account: process.env.CDK_DEFAULT_ACCOUNT, region: "ap-southeast-2" };
if (app.node.tryGetContext("provisionAiClaimIntakeTls") === "true") {
  const tls = new AiClaimIntakeTlsStack(app, `FoodtechAiClaimIntakeTls-${stage}`, { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimPrivateFoundation") === "true") {
  const mode = app.node.tryGetContext("aiClaimPrivateFoundationMode") ?? "isolated";
  const includeCustomerProxy = app.node.tryGetContext("includeCustomerWebProxy") === "true";
  const foundation = new AiClaimPrivateFoundationStack(app, `FoodtechAiClaimPrivateFoundation-${stage}`, { env }, stage, mode, includeCustomerProxy);
  Tags.of(foundation).add("Project", "foodtech");
  Tags.of(foundation).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAdminPrivateTasks") === "true") {
  const tasks = new AdminPrivateTasksStack(app, `FoodtechAdminPrivateTasks-${stage}`, { env }, stage);
  Tags.of(tasks).add("Project", "foodtech");
  Tags.of(tasks).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAdminPrivateServices") === "true") {
  const services = new AdminPrivateServicesStack(app, `FoodtechAdminPrivateServices-${stage}`, { env }, stage);
  Tags.of(services).add("Project", "foodtech");
  Tags.of(services).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerWebRuntime") === "true") {
  const runtime = new CustomerWebRuntimeStack(app, `FoodtechCustomerWebRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerCoreRuntime") === "true") {
  const runtime = new CustomerCoreRuntimeStack(app, `FoodtechCustomerCoreRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionIdentityLinkRuntime") === "true") {
  const runtime = new IdentityLinkRuntimeStack(app, `FoodtechIdentityLinkRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerChatInferenceRuntime") === "true") {
  const runtime = new CustomerChatInferenceRuntimeStack(app, `FoodtechCustomerChatInferenceRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerChatRuntime") === "true") {
  const runtime = new CustomerChatRuntimeStack(app, `FoodtechCustomerChatRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerChatTls") === "true") {
  const tls = new CustomerChatTlsStack(app, `FoodtechCustomerChatTls-${stage}`,
    { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCredentialRegistrationTls") === "true") {
  const tls = new CredentialRegistrationTlsStack(app, `FoodtechCredentialRegistrationTls-${stage}`,
    { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCredentialRegistrationRuntime") === "true") {
  const runtime = new CredentialRegistrationRuntimeStack(app, `FoodtechCredentialRegistrationRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimBusinessNetwork") === "true") {
  const network = new AiClaimBusinessNetworkStack(app, `FoodtechAiClaimBusinessNetwork-${stage}`, { env }, stage);
  Tags.of(network).add("Project", "foodtech");
  Tags.of(network).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimBusinessTask") === "true") {
  const task = new AiClaimBusinessTaskStack(app, `FoodtechAiClaimBusinessTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
const provisionClaimNamespace = app.node.tryGetContext("provisionAiClaimPrivateNamespace") === "true";
const provisionClaimIntakeNetwork = app.node.tryGetContext("provisionAiClaimIntakeNetwork") === "true";
const claimIntakeNamespaceMode = app.node.tryGetContext("aiClaimIntakeNamespaceMode") ?? "owned";
if (provisionClaimIntakeNetwork && claimIntakeNamespaceMode !== "owned" && claimIntakeNamespaceMode !== "external") {
  throw new Error("AI claim intake namespace mode must be owned or external");
}
if (provisionClaimNamespace && provisionClaimIntakeNetwork && claimIntakeNamespaceMode === "owned") {
  throw new Error("The standalone namespace and Intake-owned namespace cannot both be selected");
}
const claimNamespace = provisionClaimNamespace
  ? new AiClaimPrivateNamespaceStack(app, `FoodtechAiClaimPrivateNamespace-${stage}`, { env }, stage)
  : undefined;
if (claimNamespace) {
  Tags.of(claimNamespace).add("Project", "foodtech");
  Tags.of(claimNamespace).add("Environment", stage);
}
if (provisionClaimIntakeNetwork) {
  const network = new AiClaimIntakeNetworkStack(app, `FoodtechAiClaimIntakeNetwork-${stage}`,
    { env }, stage, claimIntakeNamespaceMode === "external");
  if (claimNamespace) network.addStackDependency(claimNamespace, "The reviewed private namespace must exist first");
  Tags.of(network).add("Project", "foodtech");
  Tags.of(network).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCustomerWebIngress") === "true") {
  const ingress = new CustomerWebIngressStack(app, `FoodtechCustomerWebIngress-${stage}`, { env }, stage);
  Tags.of(ingress).add("Project", "foodtech");
  Tags.of(ingress).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimQueue") === "true") {
  const stack = new AiClaimQueueStack(app, `FoodtechAiClaimQueue-${stage}`, { env }, stage);
  Tags.of(stack).add("Project", "foodtech");
  Tags.of(stack).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimSweepTask") === "true") {
  const task = new AiClaimSweepTaskStack(app, `FoodtechAiClaimSweepTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimWorkerTask") === "true") {
  const task = new AiClaimWorkerTaskStack(app, `FoodtechAiClaimWorkerTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
if (app.node.tryGetContext("provisionWithdrawalChatRecoveryTask") === "true") {
  const task = new WithdrawalChatRecoveryTaskStack(app, `FoodtechWithdrawalChatRecoveryTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
if (app.node.tryGetContext("provisionWithdrawalExpiryTask") === "true") {
  const task = new WithdrawalExpiryTaskStack(app, `FoodtechWithdrawalExpiryTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
if (app.node.tryGetContext("provisionWithdrawalDueTask") === "true") {
  const task = new WithdrawalDueTaskStack(app, `FoodtechWithdrawalDueTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}
if (app.node.tryGetContext("provisionIdentityLinkTls") === "true") {
  const stack = new IdentityLinkTlsStack(app, `FoodtechIdentityLinkTls-${stage}`,
    { env, terminationProtection: true }, stage);
  Tags.of(stack).add("Project", "foodtech");
  Tags.of(stack).add("Environment", stage);
}
if (app.node.tryGetContext("provisionIdentityLinkAccess") === "true") {
  const stack = new IdentityLinkAccessStack(app, `FoodtechIdentityLinkAccess-${stage}`, { env }, stage);
  Tags.of(stack).add("Project", "foodtech");
  Tags.of(stack).add("Environment", stage);
}
if (app.node.tryGetContext("provisionWithdrawalReservationTask") === "true") {
  const task = new WithdrawalReservationTaskStack(app, `FoodtechWithdrawalReservationTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionSourceAccessProofTask") === "true") {
  const task = new SourceAccessProofTaskStack(app, `FoodtechSourceAccessProofTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
}
const principalProvisioning = app.node.tryGetContext("principalProvisioningEnabled") ?? "false";
if (app.node.tryGetContext("provisionMealRefreshRuntime") === "true" &&
    app.node.tryGetContext("provisionMealRefreshSchedule") === "true" &&
    app.node.tryGetContext("mealRefreshLogGroupMode") !== "existing") {
  throw new Error("Manual meal refresh and schedule must not both create the shared log group; use existing mode after separate creation");
}
if (app.node.tryGetContext("provisionMealRefreshRuntime") === "true") {
  const runtime = new MealRefreshRuntimeStack(app, `FoodtechMealRefreshRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}
if (app.node.tryGetContext("provisionMealRefreshAccess") === "true") {
  const access = new MealRefreshAccessStack(app, `FoodtechMealRefreshAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}
if (app.node.tryGetContext("provisionPrivateRestSecrets") === "true") {
  const secrets = new PrivateRestSecretsStack(app, `FoodtechPrivateRestSecrets-${stage}`, { env, terminationProtection: true }, stage);
  Tags.of(secrets).add("Project", "foodtech");
  Tags.of(secrets).add("Environment", stage);
}
if (app.node.tryGetContext("provisionPrivateRestTrial") === "true") {
  const trial = new PrivateRestTrialStack(app, `FoodtechPrivateRestTrial-${stage}`, { env }, stage);
  Tags.of(trial).add("Project", "foodtech");
  Tags.of(trial).add("Environment", stage);
}
if (app.node.tryGetContext("provisionTonkatsuOllamaPublishing") === "true") {
  const publishing = new TonkatsuOllamaPublishingStack(app, `FoodtechTonkatsuOllamaPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuGatewayPublishing") === "true") {
  const publishing = new TonkatsuGatewayPublishingStack(app, `FoodtechTonkatsuGatewayPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBrokerPublishing") === "true") {
  const publishing = new TonkatsuBrokerPublishingStack(app, `FoodtechTonkatsuBrokerPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}

if (app.node.tryGetContext("provisionCollectionPublishing") === "true") {
  if (app.node.tryGetContext("provisionCollectionImagePublishing") === "true") {
    throw new Error("manual OIDC collection publishing and legacy CodeBuild publishing must not be selected together");
  }
  const publishing = new CollectionPublishingStack(app, `FoodtechCollectionPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionMockPublishing") === "true") {
  const publishing = new MockPublishingStack(app, `FoodtechMockPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (principalProvisioning !== "true" && principalProvisioning !== "false") {
  throw new Error("principalProvisioningEnabled must be true or false");
}

if (app.node.tryGetContext("provisionSourceGrantRuntime") === "true") {
  const runtime = new SourceGrantRuntimeStack(app, `FoodtechSourceGrantRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}

if (app.node.tryGetContext("provisionS3RecoveryIsolation") === "true") {
  const isolation = new S3RecoveryIsolationStack(app, `FoodtechS3RecoveryIsolation-${stage}`, { env }, stage);
  Tags.of(isolation).add("Project", "foodtech");
  Tags.of(isolation).add("Environment", stage);
}

if (app.node.tryGetContext("provisionPromptStorage") === "true") {
  const promptStorage = new PromptStorageStack(
    app, `FoodtechPromptStorage-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(promptStorage).add("Project", "foodtech");
  Tags.of(promptStorage).add("Environment", stage);
}

if (app.node.tryGetContext("provisionPromptObjectIndex") === "true") {
  const promptIndex = new PromptObjectIndexStack(
    app, `FoodtechPromptObjectIndex-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(promptIndex).add("Project", "foodtech");
  Tags.of(promptIndex).add("Environment", stage);
}

if (app.node.tryGetContext("provisionEventAuditStorage") === "true") {
  const auditStorage = new EventAuditStorageStack(
    app, `FoodtechEventAuditStorage-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(auditStorage).add("Project", "foodtech");
  Tags.of(auditStorage).add("Environment", stage);
}

if (app.node.tryGetContext("provisionDeletionAuditPublisherAccess") === "true") {
  const publisher = new DeletionAuditPublisherAccessStack(
    app, `FoodtechDeletionAuditPublisherAccess-${stage}`, { env }, stage,
  );
  Tags.of(publisher).add("Project", "foodtech");
  Tags.of(publisher).add("Environment", stage);
}

if (app.node.tryGetContext("provisionDeletionAuditReceiptKey") === "true") {
  const receiptKey = new DeletionAuditReceiptKeyStack(
    app, `FoodtechDeletionAuditReceiptKey-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(receiptKey).add("Project", "foodtech");
  Tags.of(receiptKey).add("Environment", stage);
}

if (app.node.tryGetContext("provisionDeletionAuditResumeTask") === "true") {
  const auditResume = new DeletionAuditResumeTaskStack(app, `FoodtechDeletionAuditResumeTask-${stage}`, { env }, stage);
  Tags.of(auditResume).add("Project", "foodtech");
  Tags.of(auditResume).add("Environment", stage);
}

if (app.node.tryGetContext("provisionS3RecoveryRuntime") === "true") {
  const runtime = new S3RecoveryRuntimeStack(app, `FoodtechS3RecoveryRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}

if (app.node.tryGetContext("provisionSyntheticRestoreFixture") === "true") {
  new SyntheticRestoreFixtureStack(app, `FoodtechSyntheticRestoreFixture-${stage}`, { env }, stage);
}

if (app.node.tryGetContext("provisionS3RecoveryVerification") === "true") {
  new S3RecoveryVerificationStack(app, `FoodtechS3RecoveryVerification-${stage}`, { env }, stage);
}

if (app.node.tryGetContext("provisionS3RecoveryAccess") === "true") {
  const access = new S3RecoveryAccessStack(app, `FoodtechS3RecoveryAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionDeletionAuditDispatchStorage") === "true") {
  const dispatch = new DeletionAuditDispatchStorageStack(
    app, `FoodtechDeletionAuditDispatchStorage-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(dispatch).add("Project", "foodtech");
  Tags.of(dispatch).add("Environment", stage);
}

if (app.node.tryGetContext("provisionBillingLedgerStorage") === "true") {
  const ledger = new BillingLedgerStorageStack(
    app, `FoodtechBillingLedgerStorage-${stage}`, { env, terminationProtection: true }, stage,
  );
  Tags.of(ledger).add("Project", "foodtech");
  Tags.of(ledger).add("Environment", stage);
}

if (app.node.tryGetContext("provisionSourceGrantDeletionAccess") === "true") {
  const access = new SourceGrantDeletionAccessStack(app, `FoodtechSourceGrantDeletionAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionRecipeHistoryAccess") === "true") {
  const access = new RecipeHistoryAccessStack(app, `FoodtechRecipeHistoryAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionCombiExecutionReadProbe") === "true") {
  const probe = new CombiExecutionReadProbeStack(app, `FoodtechCombiExecutionReadProbe-${stage}`, { env }, stage);
  Tags.of(probe).add("Project", "foodtech");
  Tags.of(probe).add("Environment", stage);
}

if (app.node.tryGetContext("provisionCombiExecutionReadAccess") === "true") {
  const access = new CombiExecutionReadAccessStack(app, `FoodtechCombiExecutionReadAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuPrivateServices") === "true") {
  const services = new TonkatsuPrivateServicesStack(app, `FoodtechTonkatsuPrivateServices-${stage}`, { env }, stage);
  Tags.of(services).add("Project", "foodtech");
  Tags.of(services).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuPrivateProbe") === "true") {
  const probes = new TonkatsuPrivateProbeStack(app, `FoodtechTonkatsuPrivateProbe-${stage}`, { env }, stage);
  Tags.of(probes).add("Project", "foodtech");
  Tags.of(probes).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuPrivateNetwork") === "true") {
  const network = new TonkatsuPrivateNetworkStack(app, `FoodtechTonkatsuPrivateNetwork-${stage}`, { env }, stage);
  Tags.of(network).add("Project", "foodtech");
  Tags.of(network).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuInferenceTask") === "true") {
  const task = new TonkatsuInferenceTaskStack(app, `FoodtechTonkatsuInferenceTask-${stage}`, { env }, stage);
  Tags.of(task).add("Project", "foodtech");
  Tags.of(task).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuInferenceExecution") === "true") {
  const execution = new TonkatsuInferenceExecutionStack(app, `FoodtechTonkatsuInferenceExecution-${stage}`, { env }, stage);
  Tags.of(execution).add("Project", "foodtech");
  Tags.of(execution).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuInferenceTls") === "true") {
  const tls = new TonkatsuInferenceTlsStack(app, `FoodtechTonkatsuInferenceTls-${stage}`, { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuPeerTls") === "true") {
  const tls = new TonkatsuPeerTlsStack(app, `FoodtechTonkatsuPeerTls-${stage}`, { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBrokerTls") === "true") {
  const tls = new TonkatsuBrokerTlsStack(app, `FoodtechTonkatsuBrokerTls-${stage}`, { env, terminationProtection: true }, stage);
  Tags.of(tls).add("Project", "foodtech");
  Tags.of(tls).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBusinessTaskRole") === "true") {
  const businessRole = new TonkatsuBusinessTaskRoleStack(app, `FoodtechTonkatsuBusinessTaskRole-${stage}`, { env }, stage);
  Tags.of(businessRole).add("Project", "foodtech");
  Tags.of(businessRole).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBusinessTask") === "true") {
  const business = new TonkatsuBusinessTaskStack(app, `FoodtechTonkatsuBusinessTask-${stage}`, { env }, stage);
  Tags.of(business).add("Project", "foodtech");
  Tags.of(business).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBusinessExecution") === "true") {
  const execution = new TonkatsuBusinessExecutionStack(app, `FoodtechTonkatsuBusinessExecution-${stage}`, { env }, stage);
  Tags.of(execution).add("Project", "foodtech");
  Tags.of(execution).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuGatewayTask") === "true") {
  const gateway = new TonkatsuGatewayTaskStack(app, `FoodtechTonkatsuGatewayTask-${stage}`, { env }, stage);
  Tags.of(gateway).add("Project", "foodtech");
  Tags.of(gateway).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuGatewayTaskRole") === "true") {
  const gatewayRole = new TonkatsuGatewayTaskRoleStack(app, `FoodtechTonkatsuGatewayTaskRole-${stage}`, { env }, stage);
  Tags.of(gatewayRole).add("Project", "foodtech");
  Tags.of(gatewayRole).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuGatewayExecution") === "true") {
  const execution = new TonkatsuGatewayExecutionStack(app, `FoodtechTonkatsuGatewayExecution-${stage}`, { env }, stage);
  Tags.of(execution).add("Project", "foodtech");
  Tags.of(execution).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBrokerExecution") === "true") {
  const execution = new TonkatsuBrokerExecutionStack(app, `FoodtechTonkatsuBrokerExecution-${stage}`, { env }, stage);
  Tags.of(execution).add("Project", "foodtech");
  Tags.of(execution).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuBrokerTask") === "true") {
  const broker = new TonkatsuBrokerTaskStack(app, `FoodtechTonkatsuBrokerTask-${stage}`, { env }, stage);
  Tags.of(broker).add("Project", "foodtech");
  Tags.of(broker).add("Environment", stage);
}

if (app.node.tryGetContext("provisionTonkatsuRecipeAccess") === "true") {
  const access = new TonkatsuRecipeAccessStack(app, `FoodtechTonkatsuRecipeAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionCombiRecipeReadAccess") === "true") {
  const access = new CombiRecipeReadAccessStack(app, `FoodtechCombiRecipeReadAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionRecipeSourceAccess") === "true") {
  const access = new RecipeSourceAccessStack(app, `FoodtechRecipeSourceAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionRecipeSourceCatalog") === "true") {
  const catalog = new RecipeSourceCatalogStack(app, `FoodtechRecipeSourceCatalog-${stage}`, { env }, stage);
  Tags.of(catalog).add("Project", "foodtech");
  Tags.of(catalog).add("Environment", stage);
}

if (app.node.tryGetContext("provisionWithdrawalIdentityProbe") === "true" &&
    app.node.tryGetContext("provisionWithdrawalIdentitySchedule") === "true" &&
    app.node.tryGetContext("identityLogGroupMode") !== "existing") {
  throw new Error("Probe and identity schedule must not both create the shared log group; use existing mode after separate creation");
}

if (app.node.tryGetContext("provisionMaintenancePublishing") === "true") {
  const publishing = new MaintenancePublishingStack(app, `FoodtechMaintenancePublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}

if (app.node.tryGetContext("provisionRuntimeFoundation") === "true") {
  const runtime = new RuntimeFoundationStack(app, `FoodtechRuntimeFoundation-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}

if (app.node.tryGetContext("provisionStandardizationExecutionAccess") === "true") {
  const access = new StandardizationExecutionAccessStack(app, `FoodtechStandardizationExecutionAccess-${stage}`, { env }, stage);
  Tags.of(access).add("Project", "foodtech");
  Tags.of(access).add("Environment", stage);
}

if (app.node.tryGetContext("provisionStandardizationRuntime") === "true") {
  const runtime = new StandardizationRuntimeStack(app, `FoodtechStandardizationRuntime-${stage}`, { env }, stage);
  Tags.of(runtime).add("Project", "foodtech");
  Tags.of(runtime).add("Environment", stage);
}

class AuthSessionsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const dueMode = this.node.tryGetContext("includeWithdrawalDueIndex") ?? "false";
    if (dueMode !== "false" && (dueMode !== "true" || stage !== "dev" || this.region !== "ap-southeast-2")) {
      throw new Error("Withdrawal due index requires an explicit Sydney development opt-in");
    }
    const table = new dynamodb.Table(this, "AuthSessions", {
      tableName: `foodtech-auth-sessions-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      timeToLiveAttribute: "expires",
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    if (dueMode === "true") {
      table.addGlobalSecondaryIndex({
        indexName: "WithdrawalDue",
        partitionKey: { name: "withdrawal_dispatch_state", type: dynamodb.AttributeType.STRING },
        sortKey: { name: "withdrawal_deadline", type: dynamodb.AttributeType.NUMBER },
        projectionType: dynamodb.ProjectionType.INCLUDE,
        nonKeyAttributes: ["withdrawal_request_id"],
      });
    }
  }
}

// Storage only: scoped identity/deletion/recovery roles and service deployment
// must be designed and verified before any of these resources are used.
class PrivacyStorageStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const key = (name: string, description: string) => new kms.Key(this, `${name}Key`, {
      description, enableKeyRotation: true, removalPolicy: RemovalPolicy.RETAIN,
    });
    const vaultKey = key("IdentityVaultStorage", "Identity Vault DynamoDB encryption");
    const capsuleKey = key("LinkCapsuleStorage", "Link Capsule DynamoDB encryption");
    const registryKey = key("DeletionRegistryStorage", "Deletion Registry DynamoDB encryption");
    const progressStorageKey = key("DeletionProgressStorage", "Deletion progress DynamoDB encryption");
    const progressEnvelopeKey = key("DeletionProgressEnvelope", "Deletion progress checkpoint envelope encryption");
    // This key protects registry locator ciphertext, independently of table SSE.
    // Its KMS permissions are intentionally not granted to any service here.
    const locatorKey = key("DeletionLocator", "Deletion Registry locator envelope encryption");
    const table = (id: string, tableName: string, encryptionKey: kms.Key, ttl?: string) =>
      new dynamodb.Table(this, id, {
        tableName,
        partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
        sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
        billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
        encryption: dynamodb.TableEncryption.CUSTOMER_MANAGED,
        encryptionKey,
        pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
        deletionProtection: true,
        timeToLiveAttribute: ttl,
        removalPolicy: RemovalPolicy.RETAIN,
      });
    const vault = table("IdentityVault", `foodtech-identity-vault-${stage}`, vaultKey);
    const capsule = table("LinkCapsule", `foodtech-link-capsule-${stage}`, capsuleKey);
    const registry = table("DeletionRegistry", `foodtech-deletion-registry-${stage}`, registryKey, "ttl_delete_after");
    const progress = table("DeletionProgress", `foodtech-deletion-progress-${stage}`, progressStorageKey);
    new CfnOutput(this, "IdentityVaultTableName", { value: vault.tableName });
    new CfnOutput(this, "LinkCapsuleTableName", { value: capsule.tableName });
    new CfnOutput(this, "DeletionRegistryTableName", { value: registry.tableName });
    new CfnOutput(this, "DeletionLocatorKeyArn", { value: locatorKey.keyArn });
    new CfnOutput(this, "DeletionProgressTableName", { value: progress.tableName });
    new CfnOutput(this, "DeletionProgressEnvelopeKeyArn", { value: progressEnvelopeKey.keyArn });
  }
}

// Opt-in key: the API execution role and deployment are configured separately.
class AuthRefreshKeyStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const key = new kms.Key(this, "SessionRefreshKey", {
      alias: `foodtech/session-refresh-${stage}`,
      description: `Foodtech ${stage} Cognito session refresh tokens`,
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    new CfnOutput(this, "SessionRefreshKeyArn", { value: key.keyArn });
  }
}

class AuthIdentityStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const customerCallback = app.node.tryGetContext("customerCallback");
    const adminCallback = app.node.tryGetContext("adminCallback");
    const customerWeb = app.node.tryGetContext("customerWeb");
    const adminWeb = app.node.tryGetContext("adminWeb");
    const domainPrefix = app.node.tryGetContext("cognitoDomainPrefix");
    if (![customerCallback, adminCallback, customerWeb, adminWeb, domainPrefix].every(Boolean)) {
      throw new Error("identity stack requires both callback/web URLs and cognitoDomainPrefix contexts");
    }
    const pool = new cognito.UserPool(this, "UserPool", {
      userPoolName: `foodtech-auth-${stage}`,
      featurePlan: cognito.FeaturePlan.ESSENTIALS,
      selfSignUpEnabled: true,
      signInAliases: { email: true },
      autoVerify: { email: true },
      accountRecovery: cognito.AccountRecovery.EMAIL_ONLY,
      mfa: cognito.Mfa.OPTIONAL,
      mfaSecondFactor: { otp: true, sms: false },
      passwordPolicy: {
        minLength: 12, requireLowercase: true, requireUppercase: true,
        requireDigits: true, requireSymbols: true,
      },
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const domain = pool.addDomain("Domain", {
      cognitoDomain: { domainPrefix },
      managedLoginVersion: cognito.ManagedLoginVersion.NEWER_MANAGED_LOGIN,
    });
    const createClient = (name: string, callback: string, web: string) => pool.addClient(name, {
      userPoolClientName: `foodtech-${name.toLowerCase()}-${stage}`,
      generateSecret: false,
      authFlows: name === "Admin" ? { userPassword: true, userSrp: true } : undefined,
      preventUserExistenceErrors: true,
      enableTokenRevocation: true,
      refreshTokenRotationGracePeriod: Duration.seconds(10),
      refreshTokenValidity: Duration.days(1),
      accessTokenValidity: Duration.hours(1),
      idTokenValidity: Duration.hours(1),
      supportedIdentityProviders: [cognito.UserPoolClientIdentityProvider.COGNITO],
      oAuth: {
        flows: { authorizationCodeGrant: true },
        callbackUrls: [callback], logoutUrls: [web],
        scopes: [cognito.OAuthScope.OPENID, cognito.OAuthScope.EMAIL, cognito.OAuthScope.PROFILE,
          ...(name === "Customer" ? [cognito.OAuthScope.COGNITO_ADMIN] : [])],
      },
    });
    const customer = createClient("Customer", customerCallback, customerWeb);
    const admin = createClient("Admin", adminCallback, adminWeb);
    new cognito.UserPoolGroup(this, "AdminGroup", { userPool: pool, groupName: "foodtech-admin" });
    for (const [name, client] of [["Customer", customer], ["Admin", admin]] as const) {
      const branding = new cognito.CfnManagedLoginBranding(this, `${name}Branding`, {
        userPoolId: pool.userPoolId, clientId: client.userPoolClientId, useCognitoProvidedValues: true,
      });
      branding.node.addDependency(domain);
    }
  }
}

class MinimalDataFlowStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const collectionMode = this.node.tryGetContext("collectionInfrastructureMode") ?? "create";
    if (collectionMode !== "create" && collectionMode !== "deferred") {
      throw new Error("collectionInfrastructureMode must be create or deferred");
    }
    const createCollection = collectionMode === "create";
    const table = new dynamodb.Table(this, "DataFlow", {
      tableName: `foodtech-data-flow-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const queue = (id: string) => new sqs.Queue(this, id, {
      queueName: `foodtech-${id.toLowerCase()}-${stage}.fifo`,
      fifo: true,
      contentBasedDeduplication: false,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      visibilityTimeout: Duration.seconds(30),
    });
    const ingestionDlq = createCollection ? new s3.Bucket(this, "IngestionDlq", {
      blockPublicAccess: s3.BlockPublicAccess.BLOCK_ALL,
      encryption: s3.BucketEncryption.S3_MANAGED,
      enforceSSL: true,
      removalPolicy: RemovalPolicy.RETAIN,
    }) : undefined;
    const processingDlq = queue("ProcessingDlq");
    const quarantine = queue("StandardizationDlq");
    const ordered = new sqs.Queue(this, "Ordered", {
      queueName: `foodtech-ordered-${stage}.fifo`,
      fifo: true,
      contentBasedDeduplication: false,
      encryption: sqs.QueueEncryption.SQS_MANAGED,
      enforceSSL: true,
      visibilityTimeout: Duration.seconds(30),
      deadLetterQueue: { queue: processingDlq, maxReceiveCount: 3 },
    });
    const collectorRole = createCollection ? new iam.Role(this, "CollectionAdapterTaskRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", {
        conditions: {
          ArnLike: { "aws:SourceArn": `arn:${this.partition}:ecs:${this.region}:${this.account}:*` },
          StringEquals: { "aws:SourceAccount": this.account },
        },
      }),
      description: "ECS task access for read-only equipment collection and quarantine",
    }) : undefined;
    if (collectorRole && ingestionDlq) {
      table.grant(collectorRole, "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:UpdateItem");
      collectorRole.addToPolicy(new iam.PolicyStatement({
        actions: ["dynamodb:DeleteItem"], resources: [table.tableArn],
        conditions: { "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["STREAM#*"] },
                      Null: { "dynamodb:LeadingKeys": "false" } },
      }));
      ordered.grant(collectorRole, "sqs:SendMessage");
      collectorRole.addToPolicy(new iam.PolicyStatement({
        actions: ["s3:PutObject"], resources: [ingestionDlq.arnForObjects("ingestion/*")],
      }));
    }
    if (app.node.tryGetContext("provisionRestCollectionTask") === "true") {
      if (!collectorRole || !ingestionDlq) throw new Error("collection tasks require collectionInfrastructureMode=create");
      const required = (name: string): string => {
        const value = app.node.tryGetContext(name);
        if (typeof value !== "string" || !value.trim()) throw new Error(`${name} context is required`);
        return value.trim();
      };
      const repo = required("collectionImageRepository");
      const digest = required("collectionImageDigest");
      if (app.node.tryGetContext("collectionImageTag") !== undefined) {
        throw new Error("collectionImageTag is not supported; use collectionImageDigest");
      }
      const secretArn = required("collectionMockSecretArn");
      const mockUrl = required("collectionMockBaseUrl");
      if (!/^[a-z0-9]+(?:[._/-][a-z0-9]+)*$/.test(repo) ||
          !/^sha256:[a-f0-9]{64}$/.test(digest)) {
        throw new Error("collection image requires a valid repository and immutable sha256 digest");
      }
      if (!/^arn:[^:]+:secretsmanager:[^:]+:[0-9]{12}:secret:.+/.test(secretArn)) {
        throw new Error("collectionMockSecretArn must be a complete Secrets Manager ARN");
      }
      let parsed: URL;
      try { parsed = new URL(mockUrl); } catch { throw new Error("collectionMockBaseUrl must be an HTTPS URL"); }
      if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.search || parsed.hash ||
          (parsed.pathname !== "/" && parsed.pathname !== "")) {
        throw new Error("collectionMockBaseUrl must be an HTTPS origin");
      }
      const repository = ecr.Repository.fromRepositoryName(this, "CollectionImage", repo);
      const secret = secretsmanager.Secret.fromSecretCompleteArn(this, "CollectionMockSecret", secretArn);
      const task = new ecs.FargateTaskDefinition(this, "RestCollectionTask", {
        cpu: 256, memoryLimitMiB: 512, taskRole: collectorRole,
        runtimePlatform: { operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          cpuArchitecture: ecs.CpuArchitecture.X86_64 },
      });
      const logGroup = new logs.LogGroup(this, "RestCollectionLogs", {
        logGroupName: `/foodtech/${stage}/rest-collection`, retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      task.addContainer("App", {
        image: ecs.ContainerImage.fromEcrRepository(repository, digest), essential: true, user: "10001",
        environment: { FOODTECH_MOCK_BASE_URL: parsed.origin, FOODTECH_DATA_TABLE: table.tableName,
          FOODTECH_ORDERED_QUEUE_URL: ordered.queueUrl, FOODTECH_INGESTION_DLQ_BUCKET: ingestionDlq.bucketName },
        secrets: { FOODTECH_MOCK_CLIENT_ID: ecs.Secret.fromSecretsManager(secret, "client_id"),
          FOODTECH_MOCK_CLIENT_SECRET: ecs.Secret.fromSecretsManager(secret, "client_secret"),
          FOODTECH_MOCK_CA_PEM: ecs.Secret.fromSecretsManager(secret, "ca_pem") },
        logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup }),
      });
      secret.grantRead(task.executionRole!);
      new CfnOutput(this, "RestCollectionTaskArn", { value: task.taskDefinitionArn });
    }
    if (app.node.tryGetContext("provisionMqttCollectionTask") === "true") {
      if (!collectorRole || !ingestionDlq) throw new Error("collection tasks require collectionInfrastructureMode=create");
      const required = (name: string): string => {
        const value = app.node.tryGetContext(name);
        if (typeof value !== "string" || !value.trim()) throw new Error(`${name} context is required`);
        return value.trim();
      };
      const repo = required("collectionImageRepository");
      const digest = required("collectionImageDigest");
      if (app.node.tryGetContext("collectionImageTag") !== undefined) {
        throw new Error("collectionImageTag is not supported; use collectionImageDigest");
      }
      const secretArn = required("collectionMqttSecretArn");
      const host = required("collectionMqttHost");
      const port = required("collectionMqttPort");
      if (!/^[a-z0-9]+(?:[._/-][a-z0-9]+)*$/.test(repo) ||
          !/^sha256:[a-f0-9]{64}$/.test(digest)) {
        throw new Error("collection image requires a valid repository and immutable sha256 digest");
      }
      if (!/^arn:[^:]+:secretsmanager:[^:]+:[0-9]{12}:secret:.+/.test(secretArn)) {
        throw new Error("collectionMqttSecretArn must be a complete Secrets Manager ARN");
      }
      if (!/^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$/.test(host) ||
          !/^[0-9]{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
        throw new Error("MQTT host and port are invalid");
      }
      const repository = ecr.Repository.fromRepositoryName(this, "MqttCollectionImage", repo);
      const secret = secretsmanager.Secret.fromSecretCompleteArn(this, "CollectionMqttSecret", secretArn);
      const task = new ecs.FargateTaskDefinition(this, "MqttCollectionTask", {
        cpu: 256, memoryLimitMiB: 512, taskRole: collectorRole,
        runtimePlatform: { operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          cpuArchitecture: ecs.CpuArchitecture.X86_64 },
      });
      const logGroup = new logs.LogGroup(this, "MqttCollectionLogs", {
        logGroupName: `/foodtech/${stage}/mqtt-collection`, retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      task.addContainer("App", {
        image: ecs.ContainerImage.fromEcrRepository(repository, digest), essential: true, user: "10001",
        environment: { FOODTECH_COLLECTION_PROTOCOL: "mqtt", FOODTECH_MQTT_HOST: host, FOODTECH_MQTT_PORT: port,
          FOODTECH_DATA_TABLE: table.tableName, FOODTECH_ORDERED_QUEUE_URL: ordered.queueUrl,
          FOODTECH_INGESTION_DLQ_BUCKET: ingestionDlq.bucketName },
        secrets: { FOODTECH_MQTT_USER: ecs.Secret.fromSecretsManager(secret, "username"),
          FOODTECH_MQTT_PASSWORD: ecs.Secret.fromSecretsManager(secret, "password"),
          FOODTECH_MQTT_CLIENT_ID: ecs.Secret.fromSecretsManager(secret, "client_id"),
          FOODTECH_MOCK_CA_PEM: ecs.Secret.fromSecretsManager(secret, "ca_pem") },
        logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup }),
      });
      secret.grantRead(task.executionRole!);
      new CfnOutput(this, "MqttCollectionTaskArn", { value: task.taskDefinitionArn });
    }
    if (app.node.tryGetContext("provisionOpcUaJsonCollectionTask") === "true") {
      if (!collectorRole || !ingestionDlq) throw new Error("collection tasks require collectionInfrastructureMode=create");
      const required = (name: string): string => {
        const value = app.node.tryGetContext(name);
        if (typeof value !== "string" || !value.trim()) throw new Error(`${name} context is required`);
        return value.trim();
      };
      const repo = required("collectionImageRepository");
      const digest = required("collectionImageDigest");
      if (app.node.tryGetContext("collectionImageTag") !== undefined) {
        throw new Error("collectionImageTag is not supported; use collectionImageDigest");
      }
      const secretArn = required("collectionUaJsonSecretArn");
      const mockUrl = required("collectionUaJsonBaseUrl");
      if (!/^[a-z0-9]+(?:[._/-][a-z0-9]+)*$/.test(repo) ||
          !/^sha256:[a-f0-9]{64}$/.test(digest)) {
        throw new Error("collection image requires a valid repository and immutable sha256 digest");
      }
      if (!/^arn:[^:]+:secretsmanager:[^:]+:[0-9]{12}:secret:.+/.test(secretArn)) {
        throw new Error("collectionUaJsonSecretArn must be a complete Secrets Manager ARN");
      }
      let parsed: URL;
      try { parsed = new URL(mockUrl); } catch { throw new Error("collectionUaJsonBaseUrl must be an HTTPS URL"); }
      if (parsed.protocol !== "https:" || parsed.username || parsed.password || parsed.search || parsed.hash ||
          (parsed.pathname !== "/" && parsed.pathname !== "")) {
        throw new Error("collectionUaJsonBaseUrl must be an HTTPS origin");
      }
      const repository = ecr.Repository.fromRepositoryName(this, "OpcUaJsonCollectionImage", repo);
      const secret = secretsmanager.Secret.fromSecretCompleteArn(this, "CollectionUaJsonSecret", secretArn);
      const task = new ecs.FargateTaskDefinition(this, "OpcUaJsonCollectionTask", {
        cpu: 256, memoryLimitMiB: 512, taskRole: collectorRole,
        runtimePlatform: { operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          cpuArchitecture: ecs.CpuArchitecture.X86_64 },
      });
      const logGroup = new logs.LogGroup(this, "OpcUaJsonCollectionLogs", {
        logGroupName: `/foodtech/${stage}/opcua-json-collection`, retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      task.addContainer("App", {
        image: ecs.ContainerImage.fromEcrRepository(repository, digest), essential: true, user: "10001",
        environment: { FOODTECH_COLLECTION_PROTOCOL: "opcua-json", FOODTECH_UA_JSON_URL: parsed.origin,
          FOODTECH_DATA_TABLE: table.tableName, FOODTECH_ORDERED_QUEUE_URL: ordered.queueUrl,
          FOODTECH_INGESTION_DLQ_BUCKET: ingestionDlq.bucketName },
        secrets: { FOODTECH_MOCK_CLIENT_ID: ecs.Secret.fromSecretsManager(secret, "client_id"),
          FOODTECH_MOCK_CLIENT_SECRET: ecs.Secret.fromSecretsManager(secret, "client_secret"),
          FOODTECH_MOCK_CA_PEM: ecs.Secret.fromSecretsManager(secret, "ca_pem") },
        logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup }),
      });
      secret.grantRead(task.executionRole!);
      new CfnOutput(this, "OpcUaJsonCollectionTaskArn", { value: task.taskDefinitionArn });
    }
    if (app.node.tryGetContext("provisionOpcUaBinaryCollectionTask") === "true") {
      if (!collectorRole || !ingestionDlq) throw new Error("collection tasks require collectionInfrastructureMode=create");
      const required = (name: string): string => {
        const value = app.node.tryGetContext(name);
        if (typeof value !== "string" || !value.trim()) throw new Error(`${name} context is required`);
        return value.trim();
      };
      const repo = required("collectionImageRepository");
      const digest = required("collectionImageDigest");
      if (app.node.tryGetContext("collectionImageTag") !== undefined) {
        throw new Error("collectionImageTag is not supported; use collectionImageDigest");
      }
      const secretArn = required("collectionUaBinarySecretArn");
      const endpoint = required("collectionUaBinaryEndpoint");
      if (!/^[a-z0-9]+(?:[._/-][a-z0-9]+)*$/.test(repo) ||
          !/^sha256:[a-f0-9]{64}$/.test(digest)) {
        throw new Error("collection image requires a valid repository and immutable sha256 digest");
      }
      if (!/^arn:[^:]+:secretsmanager:[^:]+:[0-9]{12}:secret:.+/.test(secretArn)) {
        throw new Error("collectionUaBinarySecretArn must be a complete Secrets Manager ARN");
      }
      let parsed: URL;
      try { parsed = new URL(endpoint); } catch { throw new Error("invalid OPC UA endpoint"); }
      if (parsed.protocol !== "opc.tcp:" || !parsed.hostname || !parsed.port ||
          parsed.username || parsed.password || parsed.search || parsed.hash) {
        throw new Error("OPC UA endpoint must be a valid opc.tcp address");
      }
      const repository = ecr.Repository.fromRepositoryName(this, "OpcUaBinaryCollectionImage", repo);
      const secret = secretsmanager.Secret.fromSecretCompleteArn(this, "CollectionUaBinarySecret", secretArn);
      const task = new ecs.FargateTaskDefinition(this, "OpcUaBinaryCollectionTask", {
        cpu: 256, memoryLimitMiB: 512, taskRole: collectorRole,
        runtimePlatform: { operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          cpuArchitecture: ecs.CpuArchitecture.X86_64 },
      });
      const logGroup = new logs.LogGroup(this, "OpcUaBinaryCollectionLogs", {
        logGroupName: `/foodtech/${stage}/opcua-binary-collection`, retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      task.addContainer("App", {
        image: ecs.ContainerImage.fromEcrRepository(repository, digest), essential: true, user: "10001",
        environment: { FOODTECH_COLLECTION_PROTOCOL: "opcua-binary", FOODTECH_OPCUA_ENDPOINT: endpoint,
          FOODTECH_DATA_TABLE: table.tableName, FOODTECH_ORDERED_QUEUE_URL: ordered.queueUrl,
          FOODTECH_INGESTION_DLQ_BUCKET: ingestionDlq.bucketName },
        secrets: { FOODTECH_OPCUA_CLIENT_CERT_PEM: ecs.Secret.fromSecretsManager(secret, "client_cert_pem"),
          FOODTECH_OPCUA_CLIENT_KEY_PEM: ecs.Secret.fromSecretsManager(secret, "client_key_pem"),
          FOODTECH_OPCUA_SERVER_CERT_DER_BASE64: ecs.Secret.fromSecretsManager(secret, "server_cert_der_base64") },
        logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup }),
      });
      secret.grantRead(task.executionRole!);
      new CfnOutput(this, "OpcUaBinaryCollectionTaskArn", { value: task.taskDefinitionArn });
    }
    const workerRole = new iam.Role(this, "StandardizationWorkerTaskRole", {
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com", {
        conditions: {
          ArnLike: {
            "aws:SourceArn": `arn:${this.partition}:ecs:${this.region}:${this.account}:*`,
          },
          StringEquals: { "aws:SourceAccount": this.account },
        },
      }),
      description: "ECS task access for Foodtech standardization and process assessment",
    });
    table.grant(workerRole, "dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:ConditionCheckItem");
    const cookingTable = dynamodb.Table.fromTableName(
      this, "CookingJobsForWorker", `foodtech-cooking-jobs-${stage}`,
    );
    // Standardization only maintains standalone jobs and their derived views.
    // A cooking-table grant without a partition fence would also let this role
    // change canonical Combi history without the Combi writer transaction.
    workerRole.addToPolicy(new iam.PolicyStatement({
      actions: ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem", "dynamodb:ConditionCheckItem"],
      resources: [cookingTable.tableArn],
      conditions: {
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": [
          "STREAM#*",
          "SCOPE#USER#*#JOB#*",
          "SCOPE#USER#*#JOBS",
          "SCOPE#USER#*#AGGREGATE#*",
        ] },
        // IAM wildcards can span separators. Reject Combi namespaces even when
        // a malformed key also contains a standalone-job or aggregate suffix.
        "ForAllValues:StringNotLike": { "dynamodb:LeadingKeys": [
          "SCOPE#USER#*#COMBI_MEAL#*",
          "SCOPE#USER#*#COMBI_MEALS*",
          "SCOPE#USER#*#MEAL_AGGREGATE*",
        ] },
        Null: { "dynamodb:LeadingKeys": "false" },
      },
    }));
    const authTable = dynamodb.Table.fromTableName(
      this, "AuthSessionsForWorker", `foodtech-auth-sessions-${stage}`,
    );
    workerRole.addToPolicy(new iam.PolicyStatement({
      actions: ["dynamodb:ConditionCheckItem"], resources: [authTable.tableArn],
      conditions: {
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["USER#*"] },
        Null: { "dynamodb:LeadingKeys": "false" },
        StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" },
      },
    }));
    ordered.grant(workerRole, "sqs:ReceiveMessage", "sqs:DeleteMessage");
    quarantine.grant(workerRole, "sqs:SendMessage");
    if (collectorRole && ingestionDlq) {
      new CfnOutput(this, "IngestionDlqBucketName", { value: ingestionDlq.bucketName });
      new CfnOutput(this, "CollectionAdapterTaskRoleArn", { value: collectorRole.roleArn });
    }
    new CfnOutput(this, "DataTableName", { value: table.tableName });
    new CfnOutput(this, "OrderedQueueUrl", { value: ordered.queueUrl });
    new CfnOutput(this, "StandardizationDlqUrl", { value: quarantine.queueUrl });
    new CfnOutput(this, "StandardizationWorkerTaskRoleArn", { value: workerRole.roleArn });
  }
}

class CookingJobsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const table = new dynamodb.Table(this, "CookingJobs", {
      tableName: `foodtech-cooking-jobs-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    table.addGlobalSecondaryIndex({
      indexName: "MealAggregatePending",
      partitionKey: { name: "aggregate_refresh_shard", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.KEYS_ONLY,
    });
    new CfnOutput(this, "CookingJobsTableName", { value: table.tableName });
  }
}

// Disabled until the caller has validated IAM, networking, backfill and deletion-writer coordination.
class MaintenanceScheduleStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, workload: "meal-refresh" | "withdrawal-identity" = "meal-refresh") {
    super(scope, id, props);
    const identityRelease = workload === "withdrawal-identity";
    if (identityRelease && Token.isUnresolved(this.account)) {
      throw new Error("identity worker runtime requires an explicit verified CDK account");
    }
    if (!identityRelease && (Token.isUnresolved(this.account) || !/^[0-9]{12}$/.test(this.account))) {
      throw new Error("meal refresh runtime requires an explicit verified CDK account");
    }
    const arnPattern = "^arn:[a-z0-9-]+:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]+$";
    const param = (name: string, pattern: string, description: string): CfnParameter =>
      new CfnParameter(this, name, { type: "String", allowedPattern: pattern, description });
    const identityRolePattern = (kind: string) => `^arn:aws:iam::${this.account}:role/foodtech-withdrawal-identity-${kind}-${stage}$`;
    const mealRolePattern = `^arn:aws:iam::${this.account}:role/foodtech-meal-refresh-task-${stage}$`;
    const taskRole = param("TaskRoleArn", identityRelease ? identityRolePattern("task") : mealRolePattern, "Existing reviewed least-privilege task role ARN");
    const executionRole = param("ExecutionRoleArn", identityRelease ? identityRolePattern("execution") : arnPattern, "Existing ECS task execution role ARN");
    const invokeRole = param("InvokeRoleArn", identityRelease ? identityRolePattern("invoke") : arnPattern, "Existing EventBridge ECS invocation role ARN");
    {
      new CfnRule(this, identityRelease ? "SeparateIdentityWorkerRoles" : "SeparateMealRefreshRoles", { assertions: [{
        assert: Fn.conditionAnd(
          Fn.conditionNot(Fn.conditionEquals(taskRole.valueAsString, executionRole.valueAsString)),
          Fn.conditionNot(Fn.conditionEquals(taskRole.valueAsString, invokeRole.valueAsString)),
          Fn.conditionNot(Fn.conditionEquals(executionRole.valueAsString, invokeRole.valueAsString))),
        assertDescription: identityRelease ? "Identity worker, ECS execution and invocation roles must be distinct"
          : "Meal refresh worker, ECS execution and invocation roles must be distinct",
      }] });
    }
    const pool = identityRelease ? param("CognitoUserPoolId", "^ap-southeast-2_[A-Za-z0-9]+$",
      "Existing reviewed development Cognito Pool for expired identity removal") : undefined;
    const cluster = param("ClusterArn", "^arn:[a-z0-9-]+:ecs:[a-z0-9-]+:[0-9]{12}:cluster/[A-Za-z0-9_-]+$", "Existing ECS cluster ARN");
    const image = param("ImageUri", "^[0-9]{12}\\.dkr\\.ecr\\.[a-z0-9-]+\\.amazonaws\\.com\\/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$", "Immutable ECR image URI with sha256 digest");
    const subnets = new CfnParameter(this, "SubnetIds", { type: "List<AWS::EC2::Subnet::Id>", description: "Private subnets with required AWS endpoints" });
    const groups = new CfnParameter(this, "SecurityGroupIds", { type: "List<AWS::EC2::SecurityGroup::Id>", description: "Egress-restricted task security groups" });
    const queue = param("DeliveryDlqArn", "^arn:[a-z0-9-]+:sqs:[a-z0-9-]+:[0-9]{12}:[A-Za-z0-9_-]+$", "Existing EventBridge delivery DLQ ARN and policy");
    const interval = param("IntervalMinutes", "^([1-9]|[1-9][0-9]|[1-9][0-9]{2}|1[0-3][0-9]{2}|14[0-3][0-9]|1440)$",
      "Validated sweep interval in whole minutes, from 1 to 1440");
    const oneMinute = new CfnCondition(this, "OneMinute", { expression: Fn.conditionEquals(interval.valueAsString, "1") });
    const logGroup = identityRelease ? identityWorkerLogs(this, stage) : mealRefreshLogs(this, stage);
    const task = new ecs.CfnTaskDefinition(this, "WorkerTask", {
      family: `foodtech-${workload}-${stage}`, requiresCompatibilities: ["FARGATE"], networkMode: "awsvpc",
      cpu: "256", memory: "512", taskRoleArn: taskRole.valueAsString, executionRoleArn: executionRole.valueAsString,
      runtimePlatform: { operatingSystemFamily: "LINUX", cpuArchitecture: "X86_64" },
      containerDefinitions: [{ name: "worker", image: image.valueAsString, essential: true, user: "10001:10001",
        readonlyRootFilesystem: true,
        ...(identityRelease ? { entryPoint: ["python", "-m", "foodtech_business_api.withdrawal_identity_worker"] } : {}),
        stopTimeout: 30,
        ...(!identityRelease ? { privileged: false,
          linuxParameters: { capabilities: { drop: ["ALL"] } } } : {}),
        environment: identityRelease ? [
          { name: "FOODTECH_WITHDRAWAL_IDENTITY_WORKER_ENABLED", value: "true" },
          { name: "FOODTECH_WITHDRAWAL_IDENTITY_TASK_ROLE_ARN", value: taskRole.valueAsString },
          { name: "FOODTECH_WITHDRAWAL_IDENTITY_MAX_SECONDS", value: "600" },
          { name: "FOODTECH_AUTH_TABLE", value: `foodtech-auth-sessions-${stage}` },
          { name: "FOODTECH_DELETION_REGISTRY_TABLE", value: `foodtech-deletion-registry-${stage}` },
          { name: "FOODTECH_COGNITO_USER_POOL_ID", value: pool!.valueAsString },
        ] : [
          { name: "FOODTECH_MEAL_REFRESH_ENABLED", value: "true" },
          { name: "FOODTECH_MEAL_REFRESH_TASK_ROLE_ARN", value: taskRole.valueAsString },
          { name: "FOODTECH_MEAL_REFRESH_PAGE_SIZE", value: "25" },
          { name: "FOODTECH_MEAL_REFRESH_MAX_PAGES_PER_SHARD", value: "100" },
          { name: "FOODTECH_MEAL_REFRESH_MAX_SECONDS", value: "600" },
          { name: "FOODTECH_COOKING_TABLE", value: `foodtech-cooking-jobs-${stage}` },
          { name: "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED", value: principalProvisioning },
          { name: "FOODTECH_AUTH_TABLE", value: `foodtech-auth-sessions-${stage}` },
        ], logConfiguration: { logDriver: "awslogs", options: { "awslogs-group": logGroup.logGroupName,
          "awslogs-region": this.region, "awslogs-stream-prefix": "worker" } } }],
    });
    const rule = new events.CfnRule(this, "Schedule", { state: "DISABLED",
      name: identityRelease ? `foodtech-withdrawal-identity-${stage}` : mealRefreshRuleName(stage),
      description: identityRelease ? "Disabled until withdrawal identity IAM, enrollment and rollout safeguards are verified" : "Disabled until meal refresh deployment and deletion safeguards are verified",
      scheduleExpression: Token.asString(Fn.conditionIf(oneMinute.logicalId, "rate(1 minute)", `rate(${interval.valueAsString} minutes)`)),
      targets: [{ id: identityRelease ? "IdentityRelease" : "MealRefresh", arn: cluster.valueAsString, roleArn: invokeRole.valueAsString,
        deadLetterConfig: { arn: queue.valueAsString }, retryPolicy: { maximumEventAgeInSeconds: 3600, maximumRetryAttempts: 3 },
        ecsParameters: { launchType: "FARGATE", taskCount: 1, taskDefinitionArn: task.ref,
          group: `foodtech-${workload}-${stage}`, networkConfiguration: { awsVpcConfiguration: { assignPublicIp: "DISABLED",
            subnets: subnets.valueAsList, securityGroups: groups.valueAsList } } } }],
    });
    // Delivery failures and container exit failures are separate signals.
    const eventsLog = new logs.LogGroup(this, "StoppedEventsLog", {
      logGroupName: `/aws/events/foodtech/${stage}/${workload}-stopped`,
      retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const stoppedLogArn = this.formatArn({ service: "logs", resource: "log-group",
      resourceName: eventsLog.logGroupName, arnFormat: ArnFormat.COLON_RESOURCE_NAME });
    const logPolicy = new logs.CfnResourcePolicy(this, "StoppedEventsLogPolicy", {
      policyName: `foodtech-${workload}-events-${stage}`,
      policyDocument: this.toJsonString({ Version: "2012-10-17", Statement: [{ Effect: "Allow",
        Principal: { Service: ["events.amazonaws.com", "delivery.logs.amazonaws.com"] },
        Action: ["logs:CreateLogStream", "logs:PutLogEvents"], Resource: `${stoppedLogArn}:*` }] }),
    });
    const stoppedRule = new events.CfnRule(this, "StoppedTasks", { eventPattern: {
      source: ["aws.ecs"], "detail-type": ["ECS Task State Change"],
      detail: { clusterArn: [cluster.valueAsString], group: [`foodtech-${workload}-${stage}`], lastStatus: ["STOPPED"] },
    }, targets: [{ id: "StoppedLog", arn: stoppedLogArn }] });
    stoppedRule.addResourceDependency(logPolicy);
    const failedMetric = new logs.MetricFilter(this, "FailedTaskMetric", { logGroup: eventsLog,
      metricNamespace: identityRelease ? "Foodtech/WithdrawalIdentity" : "Foodtech/MealRefresh", metricName: `TaskFailed-${stage}`, metricValue: "1",
      filterPattern: logs.FilterPattern.literal("{ ($.detail.containers[0].exitCode != 0) || ($.detail.containers[0].exitCode NOT EXISTS) }") });
    const alarm = new cloudwatch.Alarm(this, "FailedTaskAlarm", { metric: failedMetric.metric({
      statistic: "Sum", period: Duration.minutes(5) }), threshold: 1, evaluationPeriods: 1,
      treatMissingData: cloudwatch.TreatMissingData.NOT_BREACHING,
      alarmDescription: identityRelease ? "Withdrawal identity ECS task stopped with nonzero or unavailable container exit code" : "Meal refresh ECS task stopped with nonzero or unavailable container exit code" });
    new CfnOutput(this, "TaskDefinitionArn", { value: task.ref });
    new CfnOutput(this, "DisabledScheduleArn", { value: rule.attrArn });
    new CfnOutput(this, "FailedTaskAlarmName", { value: alarm.alarmName });
  }
}

class TierRequestsStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const table = new dynamodb.Table(this, "TierRequests", {
      tableName: `foodtech-tier-requests-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
      removalPolicy: RemovalPolicy.RETAIN,
    });
    table.addGlobalSecondaryIndex({
      indexName: "PendingRequests",
      partitionKey: { name: "queue_status", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "queue_sort", type: dynamodb.AttributeType.STRING },
      projectionType: dynamodb.ProjectionType.ALL,
    });
    new CfnOutput(this, "TierRequestsTableName", { value: table.tableName });
  }
}

class AiExecutionRegistryStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const table = new dynamodb.Table(this, "AiExecutionRegistry", {
      tableName: `foodtech-ai-execution-registry-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      timeToLiveAttribute: "expires",
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
      removalPolicy: RemovalPolicy.RETAIN,
    });
    new CfnOutput(this, "AiExecutionRegistryTableName", { value: table.tableName });
  }
}

class CredentialVaultStack extends Stack {
  readonly registrationRole: iam.Role;
  readonly gatewayRole: iam.Role;
  readonly vaultTable: dynamodb.Table;
  readonly storageKey: kms.Key;
  readonly transferKey: kms.Key;
  readonly hmacKey: kms.Key;
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const keyPeriod = app.node.tryGetContext("credentialKeyPeriod");
    if (!/^\d{4}-(0[1-9]|1[0-2])$/.test(keyPeriod ?? "")) {
      throw new Error("credentialKeyPeriod must be YYYY-MM for the initial key pool");
    }
    const table = new dynamodb.Table(this, "CredentialVault", {
      tableName: `foodtech-ai-credential-vault-${stage}`,
      partitionKey: { name: "pk", type: dynamodb.AttributeType.STRING },
      sortKey: { name: "sk", type: dynamodb.AttributeType.STRING },
      billingMode: dynamodb.BillingMode.PAY_PER_REQUEST,
      encryption: dynamodb.TableEncryption.AWS_MANAGED,
      pointInTimeRecoverySpecification: { pointInTimeRecoveryEnabled: true, recoveryPeriodInDays: 7 },
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const key = new kms.Key(this, "CredentialStorageKey", {
      alias: `alias/foodtech/ai-credential-${stage}-${keyPeriod}`,
      description: "Foodtech external AI credential envelope wrapping key",
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const transferKey = new kms.Key(this, "CredentialTransferKey", {
      alias: `alias/foodtech/ai-credential-transfer-${stage}-${keyPeriod}`,
      description: "Foodtech browser-to-registration RSA-OAEP transfer key",
      keySpec: kms.KeySpec.RSA_4096,
      keyUsage: kms.KeyUsage.ENCRYPT_DECRYPT,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const hmacKey = new kms.Key(this, "CredentialPseudonymKey", {
      alias: `alias/foodtech/ai-credential-hmac-${stage}-${keyPeriod}`,
      description: "Foodtech credential tenant pseudonym HMAC key",
      keySpec: kms.KeySpec.HMAC_256,
      keyUsage: kms.KeyUsage.GENERATE_VERIFY_MAC,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const taskTrust = () => new iam.ServicePrincipal("ecs-tasks.amazonaws.com", {
      conditions: {
        ArnLike: { "aws:SourceArn": `arn:${this.partition}:ecs:${this.region}:${this.account}:*` },
        StringEquals: { "aws:SourceAccount": this.account },
      },
    });
    const registration = new iam.Role(this, "CredentialRegistrationTaskRole", {
      assumedBy: taskTrust(),
      description: "Write-only credential vault and data-key generation for registration",
    });
    const gateway = new iam.Role(this, "AiGatewayTaskRole", {
      assumedBy: taskTrust(),
      description: "Credential vault read and storage-key decrypt for AI Gateway only",
    });
    this.registrationRole = registration;
    this.gatewayRole = gateway;
    this.vaultTable = table;
    this.storageKey = key;
    this.transferKey = transferKey;
    this.hmacKey = hmacKey;
    table.grant(registration, "dynamodb:PutItem");
    const authForRegistration = dynamodb.Table.fromTableName(
      this, "AuthSessionsForCredentialRegistration", `foodtech-auth-sessions-${stage}`,
    );
    // A broad base Allow would override the separate history checker boundary.
    // Both services only check their active USER; history CONTROL checks belong
    // to the independently reviewed history access policy.
    for (const role of [registration, gateway]) {
      const grant = authForRegistration.grant(role, "dynamodb:ConditionCheckItem");
      for (const statement of [...grant.principalStatements, ...grant.resourceStatements]) {
        statement.addCondition("ForAllValues:StringLike", { "dynamodb:LeadingKeys": ["USER#*"] });
        statement.addCondition("Null", { "dynamodb:LeadingKeys": "false" });
        statement.addCondition("StringEquals", {
          "aws:RequestedRegion": this.region, "dynamodb:ReturnValues": "NONE",
        });
      }
    }
    table.grant(gateway, "dynamodb:GetItem");
    const registry = dynamodb.Table.fromTableName(
      this, "ExecutionRegistryForGateway", `foodtech-ai-execution-registry-${stage}`,
    );
    registry.grant(gateway, "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
      "dynamodb:ConditionCheckItem");
    gateway.addToPolicy(new iam.PolicyStatement({
      actions: ["dynamodb:DeleteItem"],
      resources: [registry.tableArn],
      conditions: {
        "ForAllValues:StringLike": { "dynamodb:LeadingKeys": ["ACTIVE#*"] },
        Null: { "dynamodb:LeadingKeys": "false" },
        StringEquals: { "dynamodb:EnclosingOperation": "TransactWriteItems" },
      },
    }));
    registry.grant(registration, "dynamodb:PutItem");
    const restrictContext = (grant: iam.Grant) => {
      for (const statement of [...grant.principalStatements, ...grant.resourceStatements]) {
        statement.addCondition("StringEquals", {
          "kms:EncryptionContext:purpose": "EXTERNAL_AI_CREDENTIAL",
          "kms:EncryptionContext:environment": stage,
        });
      }
    };
    restrictContext(key.grant(registration, "kms:GenerateDataKey"));
    restrictContext(key.grant(gateway, "kms:Decrypt"));
    transferKey.grant(registration, "kms:GetPublicKey");
    const transferDecrypt = transferKey.grant(registration, "kms:Decrypt");
    for (const statement of [...transferDecrypt.principalStatements, ...transferDecrypt.resourceStatements]) {
      statement.addCondition("StringEquals", { "kms:EncryptionAlgorithm": "RSAES_OAEP_SHA_256" });
    }
    hmacKey.grant(registration, "kms:GenerateMac");
    new CfnOutput(this, "CredentialVaultTableName", { value: table.tableName });
    new CfnOutput(this, "CredentialStorageKeyArn", { value: key.keyArn });
    new CfnOutput(this, "CredentialTransferKeyArn", { value: transferKey.keyArn });
    new CfnOutput(this, "CredentialPseudonymKeyArn", { value: hmacKey.keyArn });
    new CfnOutput(this, "CredentialRegistrationTaskRoleArn", { value: registration.roleArn });
    new CfnOutput(this, "AiGatewayTaskRoleArn", { value: gateway.roleArn });
  }
}

class AiServiceTasksStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, vault: CredentialVaultStack) {
    super(scope, id, props);
    this.templateOptions.description = "Separate credential registration and AI gateway task definitions with reviewed image digests; no running services";
    this.templateOptions.metadata = { AWSToolsMetrics: { AWSAgentToolkit: "aws-cloudformation@3" },
      "com.aws.cloudformation.Context": { ref: [{ at: "infra/cdk/README.md", has: "AI task image, role and TLS boundaries" }] } };
    const required = (name: string): string => {
      const value = app.node.tryGetContext(name);
      if (typeof value !== "string" || !value.trim()) throw new Error(`${name} context is required`);
      return value.trim();
    };
    const image = (name: string): ecs.ContainerImage => {
      if (app.node.tryGetContext(`${name}Tag`) !== undefined) {
        throw new Error(`${name}Tag is not supported; use an immutable sha256 digest`);
      }
      const repositoryName = required(`${name}Repository`);
      const digest = required(`${name}Digest`);
      if (!/^[a-z0-9]+(?:[._/-][a-z0-9]+)*$/.test(repositoryName) ||
          /^(?:[0-9]{12}[.]dkr[.]ecr(?:-fips)?[.]|public[.]ecr[.]aws\/)/.test(repositoryName)) {
        throw new Error(`${name}Repository requires an ECR repository name, not a registry URI`);
      }
      if (!/^sha256:[0-9a-f]{64}$/.test(digest)) {
        throw new Error(`${name} requires an immutable sha256 digest`);
      }
      const repository = ecr.Repository.fromRepositoryName(this, `${name}Ecr`, repositoryName);
      return ecs.ContainerImage.fromEcrRepository(repository, digest);
    };
    const registrationImage = image("registrationImage");
    const gatewayImage = image("gatewayImage");
    const tlsSecret = (name: string) => {
      const arn = required(name);
      if (!/^arn:[^:]+:secretsmanager:[^:]+:[0-9]{12}:secret:.+/.test(arn)) {
        throw new Error(`${name} must be a complete Secrets Manager ARN`);
      }
      return secretsmanager.Secret.fromSecretCompleteArn(this, name, arn);
    };
    const registrationTls = tlsSecret("registrationTlsSecretArn");
    const gatewayTls = tlsSecret("gatewayTlsSecretArn");
    const definition = (name: string, role: iam.IRole, memory: number, secret: secretsmanager.ISecret,
                        family?: string, tlsVersion?: string) => {
      const task = new ecs.FargateTaskDefinition(this, `${name}Task`, {
        cpu: 512, memoryLimitMiB: memory, taskRole: role, family,
        runtimePlatform: { operatingSystemFamily: ecs.OperatingSystemFamily.LINUX,
          cpuArchitecture: ecs.CpuArchitecture.X86_64 },
      });
      (task.node.defaultChild as ecs.CfnTaskDefinition).addMetadata("com.aws.cloudformation.Context", {
        why: "Bind each service to reviewed image content while keeping registration and gateway authority separate",
        must: ["Reviewed immutable ECR digest", "Separate task roles and TLS secret injection", "No workload starts from this template"],
      });
      const logGroup = new logs.LogGroup(this, `${name}Logs`, {
        logGroupName: `/foodtech/${stage}/${name.toLowerCase()}`,
        retention: logs.RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      const field = (name: string) => tlsVersion
        ? ecs.Secret.fromSecretsManagerVersion(secret, { versionId: tlsVersion }, name)
        : ecs.Secret.fromSecretsManager(secret, name);
      const tlsSecrets = {
        FOODTECH_TLS_SERVER_CERT_PEM: field("server_cert_pem"),
        FOODTECH_TLS_SERVER_KEY_PEM: field("server_key_pem"),
        FOODTECH_TLS_BUSINESS_CA_PEM: field("business_ca_pem"),
      };
      return { task, logGroup, tlsSecrets };
    };
    const registration = definition("CredentialRegistration", vault.registrationRole, 1024, registrationTls);
    registration.task.addContainer("App", {
      image: registrationImage,
      essential: true,
      user: "10001",
      environment: {
        FOODTECH_SERVICE: "credential-registration",
        FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: principalProvisioning,
        FOODTECH_REGISTRATION_BIND_HOST: "0.0.0.0",
        FOODTECH_STAGE: stage,
        FOODTECH_CREDENTIAL_VAULT_TABLE: vault.vaultTable.tableName,
        FOODTECH_AI_REGISTRY_TABLE: `foodtech-ai-execution-registry-${stage}`,
        FOODTECH_AUTH_TABLE: `foodtech-auth-sessions-${stage}`,
        FOODTECH_CREDENTIAL_STORAGE_KEY_ARN: vault.storageKey.keyArn,
        FOODTECH_CREDENTIAL_TRANSFER_KEY_ARN: vault.transferKey.keyArn,
        FOODTECH_CREDENTIAL_TRANSFER_KEY_VERSION: required("credentialKeyPeriod"),
        FOODTECH_CREDENTIAL_HMAC_KEY_ARN: vault.hmacKey.keyArn,
        FOODTECH_CREDENTIAL_HMAC_KEY_VERSION: required("credentialHmacVersion"),
      },
      secrets: registration.tlsSecrets,
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup: registration.logGroup }),
      portMappings: [{ containerPort: 8444, protocol: ecs.Protocol.TCP }],
    });
    registrationTls.grantRead(registration.task.executionRole!);
    const gateway = definition("AiGateway", vault.gatewayRole, 2048, gatewayTls);
    gateway.task.addContainer("App", {
      image: gatewayImage,
      essential: true,
      user: "10001",
      environment: {
        FOODTECH_SERVICE: "ai-gateway",
        FOODTECH_PRINCIPAL_PROVISIONING_ENABLED: principalProvisioning,
        FOODTECH_GATEWAY_BIND_HOST: "0.0.0.0",
        FOODTECH_STAGE: stage,
        FOODTECH_AI_REGISTRY_TABLE: `foodtech-ai-execution-registry-${stage}`,
        FOODTECH_AUTH_TABLE: `foodtech-auth-sessions-${stage}`,
        FOODTECH_CREDENTIAL_VAULT_TABLE: vault.vaultTable.tableName,
        FOODTECH_CREDENTIAL_KMS_KEY_ARNS: vault.storageKey.keyArn,
        FOODTECH_EXTERNAL_EXECUTION_ENABLED: "false",
      },
      secrets: gateway.tlsSecrets,
      logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup: gateway.logGroup }),
      portMappings: [{ containerPort: 8443, protocol: ecs.Protocol.TCP }],
    });
    gatewayTls.grantRead(gateway.task.executionRole!);
    if (app.node.tryGetContext("provisionAiClaimIntakeTask") === "true") {
      if (required("claimIntakeTlsSecretArn") === required("gatewayTlsSecretArn") ||
          required("claimIntakeTlsSecretArn") === required("registrationTlsSecretArn")) {
        throw new Error("Claim intake requires separate TLS material");
      }
      const tlsArn = required("claimIntakeTlsSecretArn");
      const tlsKey = required("claimIntakeTlsKeyArn");
      const tlsVersion = required("claimIntakeTlsVersion");
      const base = `arn:aws:secretsmanager:${this.region}:${this.account}:secret:${claimIntakeTlsName}`;
      const keyPattern = new RegExp(`^arn:aws:kms:${this.region}:${this.account}:key/[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$`);
      const uuid = /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/;
      if (!tlsArn.startsWith(base + "-") || !/^[A-Za-z0-9]{6}$/.test(tlsArn.slice(base.length + 1))
          || !keyPattern.test(tlsKey) || !uuid.test(tlsVersion)) {
        throw new Error("Claim intake requires the reviewed TLS Secret, KMS key and exact version");
      }
      const claimTls = tlsSecret("claimIntakeTlsSecretArn");
      const claim = aiClaimIntake(this, stage);
      const intake = definition("AiClaimIntake", claim.role, 1024, claimTls, "foodtech-ai-claim-intake-dev", tlsVersion);
      intake.task.addContainer("App", {
        image: gatewayImage,
        essential: true,
        user: "10001",
        environment: claim.settings,
        secrets: intake.tlsSecrets,
        logging: ecs.LogDrivers.awsLogs({ streamPrefix: "app", logGroup: intake.logGroup }),
        portMappings: [{ containerPort: 8443, protocol: ecs.Protocol.TCP }],
        healthCheck: {
          command: ["CMD", "python", "-c",
            'import socket; socket.create_connection(("127.0.0.1", 8443), timeout=3).close()'],
          interval: Duration.seconds(15), timeout: Duration.seconds(5), retries: 3, startPeriod: Duration.seconds(45),
        },
      });
      intake.task.executionRole!.addToPrincipalPolicy(new iam.PolicyStatement({
        actions: ["kms:Decrypt"], resources: [tlsKey], conditions: { StringEquals: {
          "kms:ViaService": `secretsmanager.${this.region}.amazonaws.com`,
          "kms:EncryptionContext:SecretARN": tlsArn,
        } },
      }));
      claimTls.grantRead(intake.task.executionRole!);
      new CfnOutput(this, "AiClaimIntakeTaskArn", { value: intake.task.taskDefinitionArn });
    }
    new CfnOutput(this, "CredentialRegistrationTaskArn", { value: registration.task.taskDefinitionArn });
    new CfnOutput(this, "AiGatewayTaskArn", { value: gateway.task.taskDefinitionArn });
  }
}

class AiImagePublishingStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const repository = (id: string, name: string) => {
      const repo = new ecr.Repository(this, id, {
        repositoryName: `foodtech/${name}`,
        imageTagMutability: ecr.TagMutability.IMMUTABLE,
        encryption: ecr.RepositoryEncryption.AES_256,
        removalPolicy: RemovalPolicy.RETAIN,
      });
      repo.addLifecycleRule({ maxImageCount: 5, rulePriority: 1 });
      new CfnOutput(this, `${id}Name`, { value: repo.repositoryName });
      return repo;
    };
    const registration = repository("CredentialRegistrationImages", "credential-registration");
    const gateway = repository("AiGatewayImages", "ai-gateway");
    const logKey = new kms.Key(this, "ImageBuildLogKey", {
      enableKeyRotation: true,
      removalPolicy: RemovalPolicy.RETAIN,
      description: "Encrypt Foodtech image build logs",
    });
    logKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal(`logs.${this.region}.${this.urlSuffix}`)],
      actions: ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"],
      resources: ["*"],
      conditions: { ArnEquals: {
        "kms:EncryptionContext:aws:logs:arn":
          `arn:${this.partition}:logs:${this.region}:${this.account}:log-group:/foodtech/${stage}/ai-image-builds`,
      } },
    }));
    const logGroup = new logs.LogGroup(this, "ImageBuildLogs", {
      logGroupName: `/foodtech/${stage}/ai-image-builds`,
      encryptionKey: logKey,
      retention: logs.RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    const project = new codebuild.Project(this, "AiImageBuilder", {
      projectName: `foodtech-ai-images-${stage}`,
      description: "Explicit, commit-pinned development image publishing without GitHub AWS credentials",
      environment: {
        buildImage: codebuild.LinuxBuildImage.STANDARD_7_0,
        computeType: codebuild.ComputeType.MEDIUM,
        privileged: true,
      },
      timeout: Duration.minutes(30),
      logging: { cloudWatch: { logGroup } },
      environmentVariables: {
        SOURCE_SHA: { value: "REQUIRED_AT_START_BUILD" },
        REGISTRATION_REPOSITORY: { value: registration.repositoryUri },
        GATEWAY_REPOSITORY: { value: gateway.repositoryUri },
      },
      buildSpec: codebuild.BuildSpec.fromObject({
        version: "0.2",
        phases: {
          pre_build: { commands: [
            "echo \"$SOURCE_SHA\" | grep -Eq '^[0-9a-f]{40}$'",
            "git clone --depth 1 --branch main https://github.com/davidots429/foodtech.git source",
            "test \"$(git -C source rev-parse HEAD)\" = \"$SOURCE_SHA\"",
            "aws ecr get-login-password --region \"$AWS_DEFAULT_REGION\" | docker login --username AWS --password-stdin \"${REGISTRATION_REPOSITORY%%/*}\"",
            "IMAGE_TAG=sha-$(echo \"$SOURCE_SHA\" | cut -c1-12)",
          ] },
          build: { commands: [
            "docker build -f source/infra/containers/ai-service.Dockerfile --build-arg FOODTECH_PACKAGE=foodtech-credential-registration -t \"$REGISTRATION_REPOSITORY:$IMAGE_TAG\" source",
            "docker build -f source/infra/containers/ai-service.Dockerfile --build-arg FOODTECH_PACKAGE=foodtech-ai-gateway -t \"$GATEWAY_REPOSITORY:$IMAGE_TAG\" source",
            "docker push \"$REGISTRATION_REPOSITORY:$IMAGE_TAG\"",
            "docker push \"$GATEWAY_REPOSITORY:$IMAGE_TAG\"",
          ] },
        },
      }),
    });
    registration.grantPullPush(project);
    gateway.grantPullPush(project);
    const logGrant = logKey.grant(project, "kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*",
      "kms:GenerateDataKey*", "kms:Describe*");
    for (const statement of logGrant.principalStatements) {
      statement.addCondition("StringEquals", { "kms:ViaService": `logs.${this.region}.${this.urlSuffix}` });
    }
    new CfnOutput(this, "ImageBuildProjectName", { value: project.projectName });
  }
}

class CollectionImagePublishingStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps) {
    super(scope, id, props);
    const repository = new ecr.Repository(this, "CollectionImages", {
      repositoryName: "foodtech/collection-adapter",
      imageTagMutability: ecr.TagMutability.IMMUTABLE,
      encryption: ecr.RepositoryEncryption.AES_256,
      removalPolicy: RemovalPolicy.RETAIN,
    });
    repository.addLifecycleRule({ maxImageCount: 5, rulePriority: 1 });
    const logKey = new kms.Key(this, "CollectionImageBuildLogKey", {
      enableKeyRotation: true, removalPolicy: RemovalPolicy.RETAIN,
      description: "Encrypt Foodtech collection image build logs",
    });
    logKey.addToResourcePolicy(new iam.PolicyStatement({
      principals: [new iam.ServicePrincipal(`logs.${this.region}.${this.urlSuffix}`)],
      actions: ["kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*", "kms:GenerateDataKey*", "kms:Describe*"],
      resources: ["*"],
      conditions: { ArnEquals: { "kms:EncryptionContext:aws:logs:arn":
        `arn:${this.partition}:logs:${this.region}:${this.account}:log-group:/foodtech/${stage}/collection-image-builds` } },
    }));
    const logGroup = new logs.LogGroup(this, "CollectionImageBuildLogs", {
      logGroupName: `/foodtech/${stage}/collection-image-builds`, encryptionKey: logKey,
      retention: logs.RetentionDays.ONE_WEEK, removalPolicy: RemovalPolicy.RETAIN,
    });
    const project = new codebuild.Project(this, "CollectionImageBuilder", {
      projectName: `foodtech-collection-image-${stage}`,
      description: "Explicit, commit-pinned collection image publishing",
      environment: { buildImage: codebuild.LinuxBuildImage.STANDARD_7_0,
        computeType: codebuild.ComputeType.MEDIUM, privileged: true },
      timeout: Duration.minutes(30), logging: { cloudWatch: { logGroup } },
      environmentVariables: { SOURCE_SHA: { value: "REQUIRED_AT_START_BUILD" },
        COLLECTION_REPOSITORY: { value: repository.repositoryUri } },
      buildSpec: codebuild.BuildSpec.fromObject({
        version: "0.2",
        phases: {
          pre_build: { commands: [
            "echo \"$SOURCE_SHA\" | grep -Eq '^[0-9a-f]{40}$'",
            "git clone --depth 1 --branch main https://github.com/davidots429/foodtech.git source",
            "test \"$(git -C source rev-parse HEAD)\" = \"$SOURCE_SHA\"",
            "aws ecr get-login-password --region \"$AWS_DEFAULT_REGION\" | docker login --username AWS --password-stdin \"${COLLECTION_REPOSITORY%%/*}\"",
            "IMAGE_TAG=sha-$(echo \"$SOURCE_SHA\" | cut -c1-12)",
          ] },
          build: { commands: [
            "docker build -f source/infra/containers/collection-adapter.Dockerfile -t \"$COLLECTION_REPOSITORY:$IMAGE_TAG\" source",
            "docker push \"$COLLECTION_REPOSITORY:$IMAGE_TAG\"",
          ] },
        },
      }),
    });
    repository.grantPullPush(project);
    const logGrant = logKey.grant(project, "kms:Encrypt", "kms:Decrypt", "kms:ReEncrypt*",
      "kms:GenerateDataKey*", "kms:Describe*");
    for (const statement of logGrant.principalStatements) {
      statement.addCondition("StringEquals", { "kms:ViaService": `logs.${this.region}.${this.urlSuffix}` });
    }
    new CfnOutput(this, "CollectionImageRepositoryName", { value: repository.repositoryName });
    new CfnOutput(this, "CollectionImageBuildProjectName", { value: project.projectName });
  }
}

const sessions = new AuthSessionsStack(app, `FoodtechAuthSessions-${stage}`, { env });
Tags.of(sessions).add("Project", "foodtech");
if (app.node.tryGetContext("provisionPrivacyStorage") === "true") {
  const privacy = new PrivacyStorageStack(app, `FoodtechPrivacyStorage-${stage}`, { env, terminationProtection: true });
  Tags.of(privacy).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionAuthRefreshKey") === "true") {
  const refreshKey = new AuthRefreshKeyStack(app, `FoodtechAuthRefreshKey-${stage}`, { env });
  Tags.of(refreshKey).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionIdentity") === "true") {
  const identity = new AuthIdentityStack(app, `FoodtechAuthIdentity-${stage}`, { env });
  Tags.of(identity).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionDataFlow") === "true") {
  const dataFlow = new MinimalDataFlowStack(app, `FoodtechMinimalDataFlow-${stage}`, { env });
  Tags.of(dataFlow).add("Project", "foodtech");
} else if (app.node.tryGetContext("provisionRestCollectionTask") === "true" ||
           app.node.tryGetContext("provisionMqttCollectionTask") === "true" ||
           app.node.tryGetContext("provisionOpcUaJsonCollectionTask") === "true" ||
           app.node.tryGetContext("provisionOpcUaBinaryCollectionTask") === "true") {
  throw new Error("collection tasks require provisionDataFlow=true");
}
if (app.node.tryGetContext("provisionCookingJobs") === "true") {
  const cookingJobs = new CookingJobsStack(app, `FoodtechCookingJobs-${stage}`, { env });
  Tags.of(cookingJobs).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionMealRefreshSchedule") === "true") {
  const mealRefresh = new MaintenanceScheduleStack(app, `FoodtechMealRefreshSchedule-${stage}`, { env });
  Tags.of(mealRefresh).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionWithdrawalIdentitySchedule") === "true") {
  const identityRelease = new MaintenanceScheduleStack(app, `FoodtechWithdrawalIdentitySchedule-${stage}`, { env }, "withdrawal-identity");
  Tags.of(identityRelease).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionWithdrawalIdentityAccess") === "true") {
  const identityAccess = new WithdrawalIdentityAccessStack(app, `FoodtechWithdrawalIdentityAccess-${stage}`, { env }, stage);
  Tags.of(identityAccess).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionWithdrawalIdentityProbe") === "true") {
  const probe = new WithdrawalIdentityProbeStack(app, `FoodtechWithdrawalIdentityProbe-${stage}`, { env }, stage);
  Tags.of(probe).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionTierRequests") === "true") {
  const tierRequests = new TierRequestsStack(app, `FoodtechTierRequests-${stage}`, { env });
  Tags.of(tierRequests).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionAiExecutionRegistry") === "true") {
  const registry = new AiExecutionRegistryStack(app, `FoodtechAiExecutionRegistry-${stage}`, { env });
  Tags.of(registry).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionAiClaimIntakeTask") === "true" &&
    app.node.tryGetContext("provisionAiServiceTasks") !== "true") {
  const intake = new AiClaimIntakeTaskStack(app, `FoodtechAiClaimIntakeTask-${stage}`, { env }, stage);
  Tags.of(intake).add("Project", "foodtech");
  Tags.of(intake).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCredentialVault") === "true") {
  const vault = new CredentialVaultStack(app, `FoodtechCredentialVault-${stage}`, { env });
  Tags.of(vault).add("Project", "foodtech");
  if (app.node.tryGetContext("provisionAiServiceTasks") === "true") {
    const tasks = new AiServiceTasksStack(app, `FoodtechAiServiceTasks-${stage}`, { env }, vault);
    Tags.of(tasks).add("Project", "foodtech");
  }
} else if (app.node.tryGetContext("provisionAiServiceTasks") === "true") {
  throw new Error("provisionAiServiceTasks requires provisionCredentialVault=true");
}
if (app.node.tryGetContext("provisionCustomerWebPublishing") === "true") {
  const publishing = new CustomerWebPublishingStack(app, `FoodtechCustomerWebPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAdminWebPublishing") === "true") {
  const publishing = new AdminWebPublishingStack(app, `FoodtechAdminWebPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiClaimBusinessPublishing") === "true") {
  const publishing = new AiClaimBusinessPublishingStack(app, `FoodtechAiClaimBusinessPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionCredentialRegistrationPublishing") === "true") {
  if (app.node.tryGetContext("provisionAiImagePublishing") === "true") {
    throw new Error("manual credential registration publication and legacy AI CodeBuild publication share the registration repository");
  }
  const publishing = new CredentialRegistrationPublishingStack(app, `FoodtechCredentialRegistrationPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionWithdrawalGatewayPublishing") === "true") {
  if (app.node.tryGetContext("provisionAiImagePublishing") === "true") {
    throw new Error("manual Gateway publication and legacy AI CodeBuild publication share the Gateway repository");
  }
  const publishing = new WithdrawalGatewayPublishingStack(app, `FoodtechWithdrawalGatewayPublishing-${stage}`, { env }, stage);
  Tags.of(publishing).add("Project", "foodtech");
  Tags.of(publishing).add("Environment", stage);
}
if (app.node.tryGetContext("provisionAiImagePublishing") === "true") {
  const publishing = new AiImagePublishingStack(app, `FoodtechAiImagePublishing-${stage}`, { env });
  Tags.of(publishing).add("Project", "foodtech");
}
if (app.node.tryGetContext("provisionCollectionImagePublishing") === "true") {
  const publishing = new CollectionImagePublishingStack(app, `FoodtechCollectionImagePublishing-${stage}`, { env });
  Tags.of(publishing).add("Project", "foodtech");
}
app.synth();

