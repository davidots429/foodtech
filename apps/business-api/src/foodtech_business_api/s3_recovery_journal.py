"""Durable claims and encrypted replay evidence for the S3 restore worker."""

import hashlib
import json
import re
from datetime import timezone
from uuid import UUID, uuid5

import aws_encryption_sdk
from aws_cryptographic_material_providers.mpl import AwsCryptographicMaterialProviders
from aws_cryptographic_material_providers.mpl.config import MaterialProvidersConfig
from aws_cryptographic_material_providers.mpl.models import CreateAwsKmsKeyringInput
from aws_encryption_sdk import CommitmentPolicy
from boto3.dynamodb.types import TypeSerializer

from .deletion_checkpoint_cipher import SUITE
from .s3_recovery_replay import replay_s3_recovery
from .s3_restore_verification import S3RecoveryPlan, S3RecoveryVersionMapping


class S3RecoveryJournalConflict(RuntimeError):
    """The recovery journal cannot safely accept a claim or state transition."""


def _encode(values):
    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in values.items()}


def _json(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def s3_recovery_plan_digest(plan: S3RecoveryPlan, restored_kms_key: str) -> str:
    return hashlib.sha256(_json([
        plan.source_bucket, plan.restored_bucket, plan.prefix, plan.restore_at.astimezone(timezone.utc).isoformat(),
        [[step.key, step.source_version_id, step.delete_marker] for step in plan.steps], restored_kms_key,
    ])).hexdigest()


class S3RecoveryJournal:
    """Reserve one attempt per restored bucket in the configured progress table.

    Reservation is permanent through verification or failure. The coordinator
    supplies independent S3 writer isolation and handles eventual cleanup.
    """

    def __init__(self, *, client, table_arn: str, key_arn: str, kms_client, sdk=None, providers=None):
        table_match = re.fullmatch(
            r"arn:aws:dynamodb:ap-southeast-2:([0-9]{12}):table/foodtech-deletion-progress-[a-z0-9-]{1,32}",
            table_arn if isinstance(table_arn, str) else "",
        )
        if not table_match or not isinstance(key_arn, str) or not re.fullmatch(
                rf"arn:aws:kms:ap-southeast-2:{table_match[1]}:key/[A-Za-z0-9-]+", key_arn) or kms_client is None:
            raise ValueError("explicit same-account recovery progress table and KMS key required")
        self.client, self.table_arn, self.owner = client, table_arn, table_match[1]
        self.sdk = sdk or aws_encryption_sdk.EncryptionSDKClient(
            commitment_policy=CommitmentPolicy.REQUIRE_ENCRYPT_REQUIRE_DECRYPT, max_encrypted_data_keys=1,
        )
        providers = providers or AwsCryptographicMaterialProviders(config=MaterialProvidersConfig())
        self.keyring = providers.create_aws_kms_keyring(input=CreateAwsKmsKeyringInput(
            kms_key_id=key_arn, kms_client=kms_client,
        ))

    def replay(self, s3, *, attempt_id: str, plan: S3RecoveryPlan, restored_kms_key: str):
        if not isinstance(attempt_id, str) or str(UUID(attempt_id)) != attempt_id:
            raise ValueError("canonical S3 recovery attempt identifier required")
        if not isinstance(plan, S3RecoveryPlan) or plan.expected_owner != self.owner:
            raise ValueError("S3 recovery plan must use the journal account")

        pk = "S3_RECOVERY#" + hashlib.sha256(_json([self.owner, plan.restored_bucket])).hexdigest()
        head = {"pk": pk, "sk": "ATTEMPT"}
        steps = plan.steps
        fingerprint = s3_recovery_plan_digest(plan, restored_kms_key)
        next_index = 0

        def claim(_plan):
            try:
                self.client.put_item(
                    TableName=self.table_arn,
                    Item=_encode({**head, "attempt_id": attempt_id, "plan_digest": fingerprint,
                                  "state": "IN_PROGRESS", "next_index": 0, "step_count": len(steps)}),
                    ConditionExpression="attribute_not_exists(pk)",
                    ReturnValuesOnConditionCheckFailure="NONE",
                )
            except self.client.exceptions.ConditionalCheckFailedException:
                raise S3RecoveryJournalConflict("S3 restore bucket is already reserved") from None

        def update(index, *, expression, extra_values):
            return {
                "TableName": self.table_arn, "Key": _encode(head), "UpdateExpression": expression,
                "ConditionExpression": "attempt_id = :attempt AND plan_digest = :plan AND "
                                       "#state = :active AND next_index = :index",
                "ExpressionAttributeNames": {"#state": "state"},
                "ExpressionAttributeValues": _encode({
                    ":attempt": attempt_id, ":plan": fingerprint, ":active": "IN_PROGRESS",
                    ":index": index, **extra_values,
                }),
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }

        def record(mapping: S3RecoveryVersionMapping):
            nonlocal next_index
            if next_index >= len(steps) or (mapping.key, mapping.source_version_id) != (
                    steps[next_index].key, steps[next_index].source_version_id):
                raise S3RecoveryJournalConflict("S3 restore step is out of order")
            ciphertext, header = self.sdk.encrypt(
                source=_json([mapping.key, mapping.source_version_id, mapping.restored_version_id]),
                keyring=self.keyring, algorithm=SUITE,
                encryption_context={"purpose": "S3_RECOVERY_MAPPING", "attempt_id": attempt_id,
                                    "plan_digest": fingerprint, "index": str(next_index), "journal": self.table_arn},
            )
            if header.algorithm != SUITE or not isinstance(ciphertext, bytes) or not 1 <= len(ciphertext) <= 65536:
                raise S3RecoveryJournalConflict("S3 recovery mapping encryption did not complete")
            try:
                self.client.transact_write_items(
                    TransactItems=[
                        {"Update": update(next_index, expression="SET next_index = :next",
                                          extra_values={":next": next_index + 1})},
                        {"Put": {
                            "TableName": self.table_arn,
                            "Item": _encode({"pk": pk, "sk": f"STEP#{next_index:016d}",
                                             "encrypted_mapping": ciphertext}),
                            "ConditionExpression": "attribute_not_exists(pk)",
                            "ReturnValuesOnConditionCheckFailure": "NONE",
                        }},
                    ],
                    ClientRequestToken=str(uuid5(UUID(attempt_id), f"s3-recovery-step:{next_index}")),
                )
            except self.client.exceptions.TransactionCanceledException:
                raise S3RecoveryJournalConflict("S3 recovery mapping could not be recorded") from None
            next_index += 1

        inventory = replay_s3_recovery(s3, plan=plan, restored_kms_key=restored_kms_key,
                                       claim_destination=claim, record_mapping=record)
        if next_index != len(steps) or inventory.object_versions + inventory.delete_markers != len(steps):
            raise S3RecoveryJournalConflict("S3 recovery verification does not match the recorded steps")
        try:
            self.client.update_item(**update(
                next_index, expression="SET #state = :verified, object_versions = :objects, delete_markers = :markers",
                extra_values={":verified": "VERIFIED", ":objects": inventory.object_versions,
                              ":markers": inventory.delete_markers},
            ))
        except self.client.exceptions.ConditionalCheckFailedException:
            raise S3RecoveryJournalConflict("S3 recovery verification could not be recorded") from None
        return inventory
