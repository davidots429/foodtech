"""Verify the audit publisher's identity policy and optional bucket policy change."""

import json
import sys
from pathlib import Path


def resource(resources, kind):
    value, = (row for row in resources.values() if row["Type"] == kind)
    return value


def verify(closed, enabled):
    def template(assembly, stack):
        return json.loads((assembly / f"Foodtech{stack}-dev.template.json").read_text())

    account = "123456789012"
    region = "ap-southeast-2"
    role_arn = f"arn:aws:iam::{account}:role/foodtech-deletion-audit-publisher-dev"
    scope = "deletion/v1/????????????????.json"
    objects_arn = f"arn:aws:s3:::foodtech-event-audit-{account}-dev/{scope}"
    table_name = "foodtech-audit-dispatch-dev"
    table_arn = f"arn:aws:dynamodb:{region}:{account}:table/{table_name}"
    stack = template(closed, "DeletionAuditPublisherAccess")
    parameters = stack["Parameters"]
    assert parameters["AuditS3EndpointId"]["AllowedPattern"] == parameters["AuditDynamoEndpointId"]["AllowedPattern"]         == "^vpce-[a-f0-9]{17}$"
    assert parameters["AuditBucketKeyArn"]["AllowedPattern"].startswith(f"^arn:aws:kms:{region}:{account}:key/")
    assert parameters["AuditDispatchKeyArn"]["AllowedPattern"] == parameters["AuditBucketKeyArn"]["AllowedPattern"]
    role = resource(stack["Resources"], "AWS::IAM::Role")["Properties"]
    policy_id, = [name for name, row in stack["Resources"].items() if row["Type"] == "AWS::IAM::ManagedPolicy"]
    assert role["PermissionsBoundary"] == {"Ref": policy_id}
    assert role["ManagedPolicyArns"] == [{"Ref": policy_id}]
    assert role["RoleName"] == role_arn.rsplit("/", 1)[-1]
    assert role["AssumeRolePolicyDocument"]["Statement"] == [{
        "Action": "sts:AssumeRole", "Effect": "Allow", "Principal": {"Service": "ecs-tasks.amazonaws.com"},
        "Condition": {"StringEquals": {"aws:SourceAccount": account},
                      "ArnLike": {"aws:SourceArn": f"arn:aws:ecs:{region}:{account}:*"}},
    }]
    statements = stack["Resources"][policy_id]["Properties"]["PolicyDocument"]["Statement"]
    by_sid = {row["Sid"]: row for row in statements}
    assert len(statements) == len(by_sid) == 6
    assert all(row["Effect"] == "Allow" for row in statements)
    for sid, action in (("ReadAuditObject", "s3:GetObject"), ("AppendAuditObjectConditionally", "s3:PutObject")):
        row = by_sid[sid]
        assert (row["Resource"], row["Action"]) == (objects_arn, action)
        conditions = row["Condition"]["StringEquals"]
        assert conditions["aws:SourceVpce"] == {"Ref": "AuditS3EndpointId"}
        assert conditions["s3:ResourceAccount"] == account
    put = by_sid["AppendAuditObjectConditionally"]["Condition"]["StringEquals"]
    assert put["s3:if-none-match"] == "*" and put["s3:x-amz-server-side-encryption"] == "aws:kms"
    assert put["s3:x-amz-server-side-encryption-aws-kms-key-id"] == {"Ref": "AuditBucketKeyArn"}
    for sid, actions in (("ReadAuditDispatchPartition", {"dynamodb:GetItem"}),
                         ("TransactAuditDispatchPartition", {"dynamodb:PutItem", "dynamodb:UpdateItem"})):
        row = by_sid[sid]
        action = row["Action"]
        assert row["Resource"] == table_arn and ({action} if isinstance(action, str) else set(action)) == actions
        condition = row["Condition"]
        assert condition["StringEquals"]["aws:SourceVpce"] == {"Ref": "AuditDynamoEndpointId"}
        assert condition["Null"]["dynamodb:LeadingKeys"] == "false"
        assert condition["ForAllValues:StringEquals"] == {"dynamodb:LeadingKeys": ["EVENT_AUDIT#DELETION#V1"]}
    transaction = by_sid["TransactAuditDispatchPartition"]["Condition"]
    assert transaction["ForAnyValue:StringEquals"] == {"dynamodb:EnclosingOperation": ["TransactWriteItems"]}
    assert transaction["StringEqualsIfExists"] == {"dynamodb:ReturnValues": "NONE"}
    dynamo_key = by_sid["UseAuditDispatchKeyViaDynamoDb"]
    assert dynamo_key["Action"] == "kms:Decrypt" and dynamo_key["Resource"] == {"Ref": "AuditDispatchKeyArn"}
    assert dynamo_key["Condition"]["StringEquals"]["kms:ViaService"] == f"dynamodb.{region}.amazonaws.com"
    assert dynamo_key["Condition"]["StringEquals"]["kms:EncryptionContext:aws:dynamodb:tableName"] == table_name
    s3_key = by_sid["UseAuditObjectKeyViaS3"]
    assert set(s3_key["Action"]) == {"kms:Decrypt", "kms:GenerateDataKey"}
    assert s3_key["Resource"] == {"Ref": "AuditBucketKeyArn"}
    assert s3_key["Condition"]["StringEquals"]["kms:ViaService"] == f"s3.{region}.amazonaws.com"
    assert s3_key["Condition"]["StringLike"] == {"kms:EncryptionContext:aws:s3:arn": objects_arn}

    locked = template(closed, "EventAuditStorage")
    open_for_publish = template(enabled, "EventAuditStorage")
    locked_resources, enabled_resources = locked["Resources"], open_for_publish["Resources"]
    for kind in ("AWS::S3::Bucket", "AWS::KMS::Key"):
        assert resource(locked_resources, kind) == resource(enabled_resources, kind)
    for stack in (locked, open_for_publish):
        assert "Outputs" in stack and not any("Export" in output for output in stack["Outputs"].values())
    locked_policy = resource(locked_resources, "AWS::S3::BucketPolicy")
    enabled_policy = resource(enabled_resources, "AWS::S3::BucketPolicy")
    locked_rules, enabled_rules = [
        {row["Sid"]: row for row in policy["Properties"]["PolicyDocument"]["Statement"]}
        for policy in (locked_policy, enabled_policy)
    ]
    assert "Condition" not in locked_rules["DenyAuditObjectAccessUntilAuthorized"]
    for sid in ("RequireTls", "DenyAuditListingUntilAuthorized", "PreventEvidenceMutation"):
        assert locked_rules[sid] == enabled_rules[sid]
    assert all(row["Effect"] == "Deny" and row["Principal"] == {"AWS": "*"} for row in enabled_rules.values())
    assert enabled_rules["DenyAuditObjectAccessExceptPublisher"]["Condition"] == {
        "ArnNotEquals": {"aws:PrincipalArn": role_arn},
    }
    assert enabled_rules["RequirePublisherGatewayEndpoint"]["Condition"] == {
        "StringNotEquals": {"aws:SourceVpce": "vpce-0123456789abcdef0"},
    }
    assert enabled_rules["RequireNewAuditObject"]["Condition"] == {"StringNotEquals": {"s3:if-none-match": "*"}}
    assert enabled_rules["RequireAuditObjectKms"]["Condition"] == {
        "StringNotEquals": {"s3:x-amz-server-side-encryption": "aws:kms"},
    }
    assert enabled_rules["RequireAuditObjectKey"]["Condition"]["StringNotEquals"][
        "s3:x-amz-server-side-encryption-aws-kms-key-id"
    ].get("Fn::GetAtt", [])[-1] == "Arn"


def verify_outbox(baseline, enabled):
    def load(folder):
        return json.loads((folder / "FoodtechDeletionAuditPublisherAccess-dev.template.json").read_text())

    original, delivery = load(baseline), load(enabled)
    original_policy = resource(original["Resources"], "AWS::IAM::ManagedPolicy")["Properties"]
    delivery_policy = resource(delivery["Resources"], "AWS::IAM::ManagedPolicy")["Properties"]
    original_statements = original_policy["PolicyDocument"]["Statement"]
    delivery_statements = delivery_policy["PolicyDocument"]["Statement"]
    assert delivery_statements[:-2] == original_statements
    assert len(delivery_statements) == len(original_statements) + 2
    assert resource(original["Resources"], "AWS::IAM::Role") == resource(delivery["Resources"], "AWS::IAM::Role")
    assert "AuditOutboxTableKeyArn" not in original["Parameters"]
    assert delivery["Parameters"]["AuditOutboxTableKeyArn"]["AllowedPattern"] == \
        original["Parameters"]["AuditDispatchKeyArn"]["AllowedPattern"]
    access, key = delivery_statements[-2:]
    assert access == {
        "Sid": "DeliverExactAuditOutboxCommand", "Effect": "Allow",
        "Action": ["dynamodb:GetItem", "dynamodb:UpdateItem"],
        "Resource": "arn:aws:dynamodb:ap-southeast-2:123456789012:table/foodtech-deletion-progress-dev",
        "Condition": {
            "StringEquals": {"aws:RequestedRegion": "ap-southeast-2", "aws:SourceVpce": {"Ref": "AuditDynamoEndpointId"}},
            "ForAllValues:StringEquals": {"dynamodb:LeadingKeys": ["OUTBOX#DELETION_AUDIT"]},
            "Null": {"dynamodb:LeadingKeys": "false", "dynamodb:EnclosingOperation": "true"},
            "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"},
        },
    }
    assert key == {
        "Sid": "UseAuditOutboxTableKeyViaDynamoDb", "Effect": "Allow", "Action": "kms:Decrypt",
        "Resource": {"Ref": "AuditOutboxTableKeyArn"},
        "Condition": {"StringEquals": {
            "aws:RequestedRegion": "ap-southeast-2", "kms:ViaService": "dynamodb.ap-southeast-2.amazonaws.com",
            "kms:EncryptionContext:aws:dynamodb:subscriberId": "123456789012",
            "kms:EncryptionContext:aws:dynamodb:tableName": "foodtech-deletion-progress-dev",
        }},
    }

if __name__ == "__main__":
    verify(Path(sys.argv[1]), Path(sys.argv[2]))
    if len(sys.argv) == 4:
        verify_outbox(Path(sys.argv[1]), Path(sys.argv[3]))
