import { CfnOutput, CfnParameter, CfnRule, Fn, Stack, StackProps } from "aws-cdk-lib";
import * as iam from "aws-cdk-lib/aws-iam";
import { Construct } from "constructs";

const authTable = "foodtech-auth-sessions-dev";
const vaultTable = "foodtech-identity-vault-dev";
const capsuleTable = "foodtech-link-capsule-dev";
export const identityLinkTaskRoleName = "foodtech-identity-link-task-dev";
export const identityLinkExecutionRoleName = "foodtech-identity-link-execution-dev";

const userFields = [
  "pk", "epoch", "suspended", "deletion_lock_request", "withdrawal_status",
  "withdrawal_expiry_trial_id", "synthetic_withdrawal_test", "vault_id",
];
const vaultMetadataFields = [
  "pk", "sk", "internal_user_id", "capsule_locator", "provision_request_id", "state", "revision",
];
const capsuleMetadataFields = ["pk", "sk", "state", "revision"];

export class IdentityLinkAccessStack extends Stack {
  constructor(scope: Construct, id: string, props: StackProps, stage: string) {
    super(scope, id, props);
    const { account, region } = this;
    if (stage !== "dev" || account !== "573693340100" || region !== "ap-southeast-2") {
      throw new Error("Identity link access requires the Foodtech Sydney development account");
    }
    const keyPattern = `^arn:aws:kms:${region}:${account}:key/[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$`;
    const storageKey = (name: string, tableName: string) => new CfnParameter(this, name, {
      type: "String", allowedPattern: keyPattern, description: `Existing DynamoDB storage key for ${tableName}`,
    }).valueAsString;
    const vaultKey = storageKey("IdentityVaultStorageKeyArn", vaultTable);
    const capsuleKey = storageKey("LinkCapsuleStorageKeyArn", capsuleTable);
    new CfnRule(this, "SeparateStorageKeys", { assertions: [{
      assert: Fn.conditionNot(Fn.conditionEquals(vaultKey, capsuleKey)),
      assertDescription: "Identity Vault and Link Capsule require their distinct existing storage keys",
    }] });

    const taskRole = new iam.Role(this, "IdentityLinkTaskRole", {
      roleName: identityLinkTaskRoleName,
      assumedBy: new iam.ServicePrincipal("ecs-tasks.amazonaws.com").withConditions({
        StringEquals: { "aws:SourceAccount": account },
        ArnLike: { "aws:SourceArn": `arn:aws:ecs:${region}:${account}:*` },
      }),
      description: "Resolve and atomically establish the private customer identity link",
    });
    const requestedRegion = { "aws:RequestedRegion": region };
    const uuidKey = "????????-????-????-????-????????????";
    const locatorKey = "?".repeat(43);
    const tableGrant = (sid: string, action: "GetItem" | "UpdateItem",
      tableName: string, leadingKey: string, attributes: string[]) => {
      const read = action === "GetItem";
      taskRole.addToPolicy(new iam.PolicyStatement({
        sid, actions: [`dynamodb:${action}`],
        resources: [`arn:aws:dynamodb:${region}:${account}:table/${tableName}`],
        conditions: {
          StringEquals: {
            ...requestedRegion,
            ...(read ? { "dynamodb:Select": "SPECIFIC_ATTRIBUTES" } :
              { "dynamodb:EnclosingOperation": "TransactWriteItems" }),
          },
          "ForAllValues:StringLike": { "dynamodb:LeadingKeys": [leadingKey] },
          "ForAllValues:StringEquals": { "dynamodb:Attributes": attributes },
          Null: { "dynamodb:LeadingKeys": "false", "dynamodb:Attributes": "false",
            ...(read ? { "dynamodb:EnclosingOperation": "true" } : {}) },
          ...(read ? {} : { StringEqualsIfExists: { "dynamodb:ReturnValues": "NONE" } }),
        },
      }));
    };
    tableGrant("ReadPrincipalLink", "GetItem", authTable, "USER#*", userFields);
    tableGrant("ReadVaultMetadata", "GetItem", vaultTable, uuidKey, [...vaultMetadataFields, "deletion_request_id"]);
    tableGrant("ReadCapsuleMetadata", "GetItem", capsuleTable, locatorKey, [...capsuleMetadataFields, "deletion_request_id"]);
    // IAM includes condition fields in Attributes. The service's conditional
    // transaction is responsible for limiting the update expression to vault_id.
    tableGrant("SetPrincipalLinkInTransaction", "UpdateItem", authTable, "USER#*", userFields);
    tableGrant("CreateVaultMetadataInTransaction", "UpdateItem", vaultTable, uuidKey, vaultMetadataFields);
    tableGrant("CreateCapsuleMetadataInTransaction", "UpdateItem", capsuleTable, locatorKey, capsuleMetadataFields);

    for (const [tableName, key] of [[vaultTable, vaultKey], [capsuleTable, capsuleKey]]) {
      taskRole.addToPolicy(new iam.PolicyStatement({
        actions: ["kms:Decrypt"], resources: [key],
        conditions: { StringEquals: {
          ...requestedRegion, "kms:ViaService": `dynamodb.${region}.amazonaws.com`,
          "kms:EncryptionContext:aws:dynamodb:subscriberId": account,
          "kms:EncryptionContext:aws:dynamodb:tableName": tableName,
        } },
      }));
    }

    new CfnOutput(this, "TaskRoleArn", { value: taskRole.roleArn });
    new CfnOutput(this, "TaskRoleId", {
      value: (taskRole.node.defaultChild as iam.CfnRole).attrRoleId,
    });
    this.templateOptions.description = "Private identity linkage application role for Sydney development";
  }
}
