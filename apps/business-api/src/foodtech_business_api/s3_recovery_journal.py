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
from .synthetic_restore_fixture import recovery_journal_arn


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
            r"arn:aws:dynamodb:ap-southeast-2:([0-9]{12}):table/foodtech-(?:deletion-progress-dev|"
            r"synrestore-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}-journal)",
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

    def _context(self, attempt_id, fingerprint, index):
        return {"purpose": "S3_RECOVERY_MAPPING", "attempt_id": attempt_id,
                "plan_digest": fingerprint, "index": str(index), "journal": self.table_arn}

    def _head_key(self, bucket):
        pk = "S3_RECOVERY#" + hashlib.sha256(_json([self.owner, bucket])).hexdigest()
        return {"pk": pk, "sk": "ATTEMPT"}

    def _validate_journal_scope(self, plan):
        if not isinstance(plan, S3RecoveryPlan) or plan.expected_owner != self.owner:
            raise ValueError("S3 recovery plan must use the journal account")
        if self.table_arn != recovery_journal_arn(self.owner, plan.source_bucket, plan.restored_bucket, plan.prefix):
            raise ValueError("S3 recovery plan and journal must use the same storage scope")

    def read_verified(self, *, attempt_id: str, plan: S3RecoveryPlan, restored_kms_key: str,
                      expected_digest: str, max_steps: int) -> tuple[S3RecoveryVersionMapping, ...]:
        """Read a completed replay's exact mappings. Does not authorize deletion or opening."""
        self._validate_journal_scope(plan)
        if (not isinstance(attempt_id, str) or str(UUID(attempt_id)) != attempt_id
                or not isinstance(restored_kms_key, str) or not re.fullmatch(
                    rf"arn:aws:kms:ap-southeast-2:{self.owner}:key/[A-Za-z0-9-]+", restored_kms_key)
                or type(max_steps) is not int or not 1 <= max_steps <= 10000 or len(plan.steps) > max_steps):
            raise ValueError("explicit bounded S3 recovery journal scope required")
        fingerprint = s3_recovery_plan_digest(plan, restored_kms_key)
        if expected_digest != fingerprint:
            raise S3RecoveryJournalConflict("S3 recovery plan differs from the reviewed digest")
        count = len(plan.steps)
        markers = sum(step.delete_marker for step in plan.steps)
        key = self._head_key(plan.restored_bucket)
        expected_head = _encode({**key, "attempt_id": attempt_id, "plan_digest": fingerprint,
                                 "state": "VERIFIED", "next_index": count, "step_count": count,
                                 "object_versions": count - markers, "delete_markers": markers})

        def require_head():
            item = self.client.get_item(TableName=self.table_arn, Key=_encode(key),
                                        ConsistentRead=True).get("Item")
            if item != expected_head:
                raise S3RecoveryJournalConflict("completed S3 recovery journal does not match the reviewed attempt")

        require_head()
        refs, restored, cursor = [], set(), None
        while True:
            arguments = {"TableName": self.table_arn, "ConsistentRead": True,
                         "KeyConditionExpression": "pk = :bucket AND begins_with(sk, :step)",
                         "ExpressionAttributeValues": _encode({":bucket": key["pk"], ":step": "STEP#"}),
                         "Limit": min(100, count - len(refs) + 1)}
            if cursor is not None:
                arguments["ExclusiveStartKey"] = cursor
            page = self.client.query(**arguments)
            rows = page.get("Items")
            if (not isinstance(rows, list) or type(page.get("Count")) is not int
                    or page["Count"] != len(rows) or len(rows) > arguments["Limit"]
                    or len(rows) > count - len(refs)):
                raise S3RecoveryJournalConflict("incomplete or excess S3 recovery journal page")
            last_key = None
            for row in rows:
                index = len(refs)
                last_key = _encode({"pk": key["pk"], "sk": f"STEP#{index:016d}"})
                if (not isinstance(row, dict) or set(row) != {"pk", "sk", "encrypted_mapping"}
                        or any(row[field] != value for field, value in last_key.items())):
                    raise S3RecoveryJournalConflict("unexpected S3 recovery journal step")
                ciphertext = row["encrypted_mapping"]
                if (not isinstance(ciphertext, dict) or set(ciphertext) != {"B"}
                        or not isinstance(ciphertext["B"], bytes) or not 1 <= len(ciphertext["B"]) <= 65536):
                    raise S3RecoveryJournalConflict("invalid S3 recovery journal ciphertext")
                item = self._open_mapping(ciphertext["B"], context=self._context(attempt_id, fingerprint, index),
                                          step=plan.steps[index])
                if (item.key, item.restored_version_id) in restored:
                    raise S3RecoveryJournalConflict("duplicate restored version in the S3 recovery journal")
                restored.add((item.key, item.restored_version_id))
                refs.append(item)
            cursor = page.get("LastEvaluatedKey", {})
            if cursor == {}:
                break
            if last_key is None or cursor != last_key:
                raise S3RecoveryJournalConflict("invalid S3 recovery journal cursor")
        if len(refs) != count:
            raise S3RecoveryJournalConflict("S3 recovery journal is missing reviewed steps")
        require_head()
        return tuple(refs)

    def _open_mapping(self, ciphertext, *, context, step):
        try:
            plaintext, header = self.sdk.decrypt(source=ciphertext, keyring=self.keyring,
                                                  encryption_context=context)
            actual = header.encryption_context
            if (header.algorithm != SUITE or not isinstance(actual, dict)
                    or not set(actual) <= set(context) | {"aws-crypto-public-key"}
                    or any(actual.get(key) != value for key, value in context.items())
                    or not isinstance(plaintext, bytes) or not 1 <= len(plaintext) <= 24000):
                raise ValueError
            row = json.loads(plaintext)
            if (not isinstance(row, list) or len(row) != 3 or (row[0], row[1]) != (step.key, step.source_version_id)
                    or not isinstance(row[2], str) or not 1 <= len(row[2]) <= 1024 or row[2] == "null"
                    or _json(row) != plaintext):
                raise ValueError
            return S3RecoveryVersionMapping(*row)
        except Exception:
            # A provider exception or malformed plaintext must not expose versions or object keys.
            raise S3RecoveryJournalConflict("S3 recovery journal mapping could not be authenticated") from None

    def replay(self, s3, *, attempt_id: str, plan: S3RecoveryPlan, restored_kms_key: str):
        if not isinstance(attempt_id, str) or str(UUID(attempt_id)) != attempt_id:
            raise ValueError("canonical S3 recovery attempt identifier required")
        self._validate_journal_scope(plan)

        head = self._head_key(plan.restored_bucket)
        pk = head["pk"]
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
                encryption_context=self._context(attempt_id, fingerprint, next_index),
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
