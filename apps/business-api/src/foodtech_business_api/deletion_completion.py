"""Guard the live Tombstone completion and preserve the corresponding audit command."""

import hashlib
import hmac
import json
import re
import time
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from uuid import UUID

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .deletion_audit_chain import DeletionAuditEvidence
from .deletion_audit_dispatch import audit_evidence_fingerprint
from .deletion_audit_outbox import audit_outbox_key, published_outbox_head
from .dynamodb_restore_verification import aware_timestamp


class DeletionCompletionConflict(ValueError):
    """The active Tombstone, verified proof, or owned receipt could not be matched."""


@dataclass(frozen=True, repr=False)
class CompletionPlan:
    request_id: str
    registry_version: int
    requested_at: str
    proof_digest: str = field(repr=False)
    operational_proof_digest: str = field(repr=False)
    reconcile_until: int
    expires_at: int
    ttl_delete_after: int
    audit: DeletionAuditEvidence

    def __post_init__(self):
        try:
            if (str(UUID(self.request_id)) != self.request_id or type(self.registry_version) is not int
                    or not 1 <= self.registry_version < 2**63 - 1 or not isinstance(self.audit, DeletionAuditEvidence)
                    or any(not re.fullmatch(r"[a-f0-9]{64}", value)
                           for value in (self.proof_digest, self.operational_proof_digest))):
                raise ValueError
            requested = datetime.fromisoformat(self.requested_at)
            completed = datetime.fromisoformat(self.audit.completed_at)
            if not aware_timestamp(requested) or requested != datetime.fromisoformat(self.audit.requested_at):
                raise ValueError
            if (any(type(value) is not int for value in (self.reconcile_until, self.expires_at, self.ttl_delete_after))
                    or not completed.timestamp() < self.reconcile_until <= self.expires_at <= self.ttl_delete_after < 2**63):
                raise ValueError
        except (AttributeError, TypeError, ValueError, OverflowError):
            raise ValueError("invalid deletion completion plan") from None


def _completion_tables(account):
    if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
        raise ValueError("explicit development account required")
    prefix = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-deletion-"
    return prefix + "registry-dev", prefix + "progress-dev"


def _completion_proof_key(plan):
    return {"pk": f"COMPLETION_PROOF#{plan.request_id}", "sk": "VERIFIED"}


def _completion_proof_fields(plan):
    return {
        "state": "VERIFIED", "scope": "COMPLETE_ACCOUNT", "registry_version": plan.registry_version,
        "policy_version": plan.audit.policy_version, "operational_proof_digest": plan.operational_proof_digest,
        "requested_at": plan.requested_at, "completed_at": plan.audit.completed_at,
        "audit_event_id": plan.audit.event_id, "audit_receipt": plan.audit.deletion_receipt,
        "actor_role": plan.audit.actor_role, "reconcile_until": plan.reconcile_until,
        "expires_at": plan.expires_at, "ttl_delete_after": plan.ttl_delete_after,
    }


def _condition_failed(error):
    return (error.response.get("Error", {}).get("Code") == "TransactionCanceledException"
            and any(reason.get("Code") == "ConditionalCheckFailed"
                    for reason in (error.response.get("CancellationReasons") or [])))


class DeletionCompletionProofStore:
    """Bind the persisted operational and identity attestations to a final plan."""

    def __init__(self, client, *, account, derive_receipt, clock=time.time):
        if not callable(derive_receipt):
            raise ValueError("dedicated deletion audit receipt derivation required")
        self.registry, self.progress = _completion_tables(account)
        self.client, self.account, self.clock = client, account, clock
        self.derive_receipt, self.serializer = derive_receipt, TypeSerializer()

    def _encode(self, values):
        return {key: self.serializer.serialize(value) for key, value in values.items()}

    def record_verified(self, *, request_id: str, registry_version: int, requested_at: str,
                        operational_proof_digest: str, reconcile_until: int, expires_at: int,
                        ttl_delete_after: int, audit: DeletionAuditEvidence) -> CompletionPlan:
        """Bind both attestations. A retry must supply the original audit evidence and times."""
        plan = CompletionPlan(request_id, registry_version, requested_at, "0" * 64, operational_proof_digest,
                              reconcile_until, expires_at, ttl_delete_after, audit)
        if not datetime.fromisoformat(audit.completed_at).timestamp() <= self.clock() < reconcile_until:
            raise ValueError("completion must fall within the reviewed retention window")

        receipt = self.derive_receipt(request_id)
        if (not isinstance(receipt, str) or not re.fullmatch(r"[a-f0-9]{64}", receipt)
                or not hmac.compare_digest(receipt, audit.deletion_receipt)):
            raise ValueError("audit evidence receipt does not belong to the deletion request")

        fields = _completion_proof_fields(plan)
        proof_key = self._encode(_completion_proof_key(plan))
        material = {"schema": 1, "account": self.account, "request_id": request_id, **fields}
        raw = json.dumps(material, ensure_ascii=True, separators=(",", ":"), sort_keys=True).encode("ascii")
        plan = replace(plan, proof_digest=hashlib.sha256(raw).hexdigest())
        proof = {**proof_key, **self._encode({**fields, "proof_digest": plan.proof_digest})}

        try:
            self.client.transact_write_items(TransactItems=[
                {"ConditionCheck": {
                    "TableName": self.registry,
                    "Key": self._encode({"pk": "REGISTRY", "sk": f"REQ#{request_id}"}),
                    "ConditionExpression": "#status = :deleting AND #version = :version AND request_id = :request "
                                           "AND requested_at = :requested AND policy_version = :policy "
                                           "AND attribute_not_exists(reconciliation_hold_until)",
                    "ExpressionAttributeNames": {"#status": "status", "#version": "version"},
                    "ExpressionAttributeValues": self._encode({
                        ":deleting": "DELETING", ":version": registry_version, ":request": request_id,
                        ":requested": requested_at, ":policy": audit.policy_version,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"ConditionCheck": {
                    "TableName": self.progress,
                    "Key": self._encode({"pk": f"OPERATIONAL_PROOF#{request_id}", "sk": "VERIFIED"}),
                    "ConditionExpression": "#state = :verified AND #scope = :scope AND registry_version = :version "
                                           "AND proof_digest = :operational AND policy_version = :policy",
                    "ExpressionAttributeNames": {"#state": "state", "#scope": "scope"},
                    "ExpressionAttributeValues": self._encode({
                        ":verified": "VERIFIED", ":scope": "OPERATIONAL_STORES", ":version": registry_version,
                        ":operational": operational_proof_digest, ":policy": audit.policy_version,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"ConditionCheck": {
                    "TableName": self.progress,
                    "Key": self._encode({"pk": f"IDENTITY_PURGE#{request_id}", "sk": "VERIFIED"}),
                    "ConditionExpression": "#state = :purged AND registry_version = :version "
                                           "AND operational_proof_digest = :operational",
                    "ExpressionAttributeNames": {"#state": "state"},
                    "ExpressionAttributeValues": self._encode({
                        ":purged": "PURGED", ":version": registry_version, ":operational": operational_proof_digest,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"Put": {"TableName": self.progress, "Item": proof, "ConditionExpression": "attribute_not_exists(pk)",
                         "ReturnValuesOnConditionCheckFailure": "NONE"}},
            ])
        except ClientError as error:
            if not _condition_failed(error):
                raise
            existing = self.client.get_item(TableName=self.progress, Key=proof_key, ConsistentRead=True).get("Item")
            if existing != proof:
                raise DeletionCompletionConflict("verified deletion attestations or exact retry are unavailable") from None
        return plan


class DeletionCompletionStore:
    """Use a separately verified, immutable whole-account proof.

    The proof producer is responsible for the complete store inventory,
    writer fencing, residual verification and identity/key destruction.
    This adapter consumes that durable proof and never writes or infers it.
    """

    def __init__(self, client, *, account: str, clock=time.time):
        self.registry, self.progress = _completion_tables(account)
        self.client, self.clock, self.serializer = client, clock, TypeSerializer()

    def _encode(self, values):
        return {key: self.serializer.serialize(value) for key, value in values.items()}

    def _registry_key(self, plan):
        return self._encode({"pk": "REGISTRY", "sk": f"REQ#{plan.request_id}"})

    def _outbox_key(self, plan):
        return audit_outbox_key(plan.audit.deletion_receipt)

    def _receipt(self, plan):
        return self._encode({"state": "PENDING", "evidence": asdict(plan.audit)})

    def _completed(self, plan):
        return {
            "request_id": plan.request_id, "requested_at": plan.requested_at, "status": "COMPLETED",
            "version": plan.registry_version + 1, "completed_at": plan.audit.completed_at,
            "policy_version": plan.audit.policy_version, "completion_proof_digest": plan.proof_digest,
            "completion_operational_proof_digest": plan.operational_proof_digest,
            "reconcile_until": plan.reconcile_until, "expires_at": plan.expires_at,
            "ttl_delete_after": plan.ttl_delete_after,
        }

    def _confirmed(self, plan):
        expected = {**self._registry_key(plan), **self._encode(self._completed(plan))}
        outbox = {**self._outbox_key(plan), **self._receipt(plan)}
        # The read bypasses neither the lock nor proof requirements for new
        # writes. It only proves that the exact transaction occurred before.
        response = self.client.transact_get_items(TransactItems=[
            {"Get": {"TableName": self.registry, "Key": self._registry_key(plan),
                     "ProjectionExpression": "pk, sk, request_id, requested_at, #state, #version, completed_at, "
                                             "policy_version, completion_proof_digest, completion_operational_proof_digest, "
                                             "reconcile_until, expires_at, ttl_delete_after",
                     "ExpressionAttributeNames": {"#state": "status", "#version": "version"}}},
            {"Get": {"TableName": self.progress, "Key": self._outbox_key(plan)}},
        ])
        records = response.get("Responses", [])
        if len(records) != 2 or records[0].get("Item") != expected:
            return False
        actual = records[1].get("Item")
        return actual == outbox or published_outbox_head(
            actual, key=self._outbox_key(plan), fingerprint=audit_evidence_fingerprint(plan.audit),
        ) is not None

    def finalize(self, plan: CompletionPlan) -> bool:
        """Atomically complete a verified Tombstone and enqueue its audit receipt."""
        if not isinstance(plan, CompletionPlan):
            raise ValueError("explicit deletion completion plan required")
        if not datetime.fromisoformat(plan.audit.completed_at).timestamp() <= self.clock() < plan.reconcile_until:
            raise ValueError("completion must fall within the reviewed retention window")
        updated = self._completed(plan)
        fields = ("completed_at", "completion_proof_digest", "completion_operational_proof_digest",
                  "reconcile_until", "expires_at", "ttl_delete_after")
        update_values = {f":{field}": updated[field] for field in fields}
        try:
            self.client.transact_write_items(TransactItems=[
                {"ConditionCheck": {
                    "TableName": self.progress,
                    "Key": self._encode(_completion_proof_key(plan)),
                    "ConditionExpression": "#state = :verified AND #scope = :scope AND registry_version = :version "
                                           "AND policy_version = :policy AND proof_digest = :digest "
                                           "AND completed_at = :completed_at AND audit_event_id = :event "
                                           "AND audit_receipt = :receipt AND actor_role = :actor "
                                           "AND operational_proof_digest = :operational AND requested_at = :requested "
                                           "AND reconcile_until = :reconcile_until AND expires_at = :expires_at "
                                           "AND ttl_delete_after = :ttl_delete_after",
                    "ExpressionAttributeNames": {"#state": "state", "#scope": "scope"},
                    "ExpressionAttributeValues": self._encode({
                        ":verified": "VERIFIED", ":scope": "COMPLETE_ACCOUNT", ":version": plan.registry_version,
                        ":policy": plan.audit.policy_version, ":digest": plan.proof_digest,
                        ":completed_at": plan.audit.completed_at, ":event": plan.audit.event_id,
                        ":receipt": plan.audit.deletion_receipt, ":actor": plan.audit.actor_role,
                        ":operational": plan.operational_proof_digest, ":requested": plan.requested_at,
                        ":reconcile_until": plan.reconcile_until, ":expires_at": plan.expires_at,
                        ":ttl_delete_after": plan.ttl_delete_after,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"ConditionCheck": {
                    "TableName": self.progress,
                    "Key": self._encode({"pk": f"IDENTITY_PURGE#{plan.request_id}", "sk": "VERIFIED"}),
                    "ConditionExpression": "#state = :purged AND registry_version = :version "
                                           "AND operational_proof_digest = :operational",
                    "ExpressionAttributeNames": {"#state": "state"},
                    "ExpressionAttributeValues": self._encode({
                        ":purged": "PURGED", ":version": plan.registry_version,
                        ":operational": plan.operational_proof_digest,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"Update": {
                    "TableName": self.registry,
                    "Key": self._registry_key(plan),
                    "ConditionExpression": "#status = :deleting AND #version = :expected AND request_id = :request "
                                           "AND requested_at = :requested AND policy_version = :policy "
                                           "AND attribute_not_exists(completion_proof_digest) "
                                           "AND attribute_not_exists(reconciliation_hold_until)",
                    "UpdateExpression": "SET #status = :completed, #version = :next, " +
                                        ", ".join(f"{field} = :{field}" for field in fields),
                    "ExpressionAttributeNames": {"#status": "status", "#version": "version"},
                    "ExpressionAttributeValues": self._encode({
                        **update_values, ":deleting": "DELETING", ":completed": "COMPLETED",
                        ":expected": plan.registry_version, ":next": updated["version"], ":request": plan.request_id,
                        ":requested": plan.requested_at, ":policy": plan.audit.policy_version,
                    }),
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
                {"Put": {
                    "TableName": self.progress,
                    "Item": {**self._outbox_key(plan), **self._receipt(plan)},
                    "ConditionExpression": "attribute_not_exists(pk)",
                    "ReturnValuesOnConditionCheckFailure": "NONE",
                }},
            ])
        except ClientError as error:
            if not _condition_failed(error):
                raise
            if self._confirmed(plan):
                return False
            raise DeletionCompletionConflict("verified completion or exact retry is unavailable") from None
        return True
