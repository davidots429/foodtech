"""Persist one deletion audit append at a time and recover an interrupted publish."""

import hashlib
import json
import re
from dataclasses import asdict
from decimal import Decimal

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from .deletion_audit_chain import AuditChainHead, DeletionAuditChain, DeletionAuditEvidence

_PARTITION = "EVENT_AUDIT#DELETION#V1"


class AuditDispatchConflict(ValueError):
    """The retained publisher state does not match the supplied evidence."""


class AuditDispatchRetry(RuntimeError):
    """Another writer owns the next sequence or changed it during reservation."""


def _attributes(values):
    serializer = TypeSerializer()
    return {key: serializer.serialize(value) for key, value in values.items()}


def _sequence(value):
    if not isinstance(value, Decimal) or not value.is_finite() or value != int(value) or not 0 <= value < 2**53:
        raise AuditDispatchConflict("invalid stored audit sequence")
    return int(value)


def audit_evidence_fingerprint(evidence):
    canonical = json.dumps(asdict(evidence), sort_keys=True, separators=(",", ":")).encode("ascii")
    return hashlib.sha256(b"foodtech:deletion-audit:dispatch:v1\x00" + canonical).hexdigest()


class DeletionAuditDispatcher:
    """Use a separate private coordination table for a single ordered S3 chain.

    A caller supplies evidence only after checking whole-account completion.
    The pending command remains immutable until S3 accepts the exact payload
    and DynamoDB atomically advances the cursor. No lease expiry can reassign
    a sequence while an earlier S3 write may have succeeded.
    """

    def __init__(self, client, chain: DeletionAuditChain, *, owner: str):
        if (not isinstance(owner, str) or not re.fullmatch(r"[0-9]{12}", owner)
                or chain.scope["ExpectedBucketOwner"] != owner):
            raise ValueError("audit coordination and chain must use the same development account")
        self.client, self.chain = client, chain
        self.table = f"arn:aws:dynamodb:ap-southeast-2:{owner}:table/foodtech-audit-dispatch-dev"

    def _key(self, sort):
        return _attributes({"pk": _PARTITION, "sk": sort})

    def _read(self, sort):
        page = self.client.get_item(TableName=self.table, Key=self._key(sort), ConsistentRead=True)
        item = page.get("Item")
        if item is None:
            return None
        try:
            decoder = TypeDeserializer()
            decoded = {name: decoder.deserialize(value) for name, value in item.items()}
            if decoded.pop("pk") != _PARTITION or decoded.pop("sk") != sort:
                raise ValueError
            return decoded
        except (KeyError, TypeError, ValueError):
            raise AuditDispatchConflict("invalid audit dispatch record") from None

    def _cursor(self):
        state = self._read("HEAD")
        if state is None:
            return None, None
        try:
            sequence = _sequence(state["sequence"])
            previous = AuditChainHead(sequence, state["digest"]) if sequence else None
            pending = state.get("pending")
            if (set(state) - {"sequence", "digest", "pending"}
                    or (sequence == 0 and state.get("digest") is not None)
                    or (pending is not None and (not isinstance(pending, str)
                                                or not re.fullmatch("[a-f0-9]{64}", pending)))):
                raise ValueError
            return previous, pending
        except (KeyError, TypeError, ValueError):
            raise AuditDispatchConflict("invalid audit dispatch cursor") from None

    def _event(self, receipt):
        state = self._read(f"EVENT#{receipt}")
        if state is None:
            return None
        try:
            sequence = _sequence(state["sequence"])
            phase, digest = state["phase"], state["digest"]
            if not sequence:
                raise ValueError
            fixed = {"phase", "sequence", "digest"}
            if phase == "PENDING" and digest is None and set(state) == fixed | {"evidence"}:
                event = DeletionAuditEvidence(**state["evidence"])
                if event.deletion_receipt == receipt:
                    return event, sequence, None
            if phase == "PUBLISHED" and set(state) == fixed | {"fingerprint"}:
                fingerprint = state["fingerprint"]
                if isinstance(fingerprint, str) and re.fullmatch("[a-f0-9]{64}", fingerprint):
                    return fingerprint, sequence, AuditChainHead(sequence, digest)
            raise ValueError
        except (KeyError, TypeError, ValueError):
            raise AuditDispatchConflict("invalid audit dispatch event") from None

    def _transact(self, items):
        try:
            self.client.transact_write_items(TransactItems=items)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") != "TransactionCanceledException" or not any(
                entry.get("Code") in ("ConditionalCheckFailed", "TransactionConflict")
                for entry in error.response.get("CancellationReasons", [])
            ):
                raise
            return False
        return True

    def _reserve(self, previous, evidence):
        sequence = previous.sequence if previous else 0
        if sequence == 2**53 - 1:
            raise AuditDispatchConflict("audit sequence exhausted")
        receipt = evidence.deletion_receipt
        guard = ("attribute_not_exists(#pending) AND #sequence = :sequence AND #digest = :digest"
                 if previous else "attribute_not_exists(#pending) AND "
                                  "(attribute_not_exists(#sequence) OR (#sequence = :sequence AND #digest = :digest))")
        return self._transact([
            {"Update": {
                "TableName": self.table, "Key": self._key("HEAD"),
                "UpdateExpression": "SET #sequence = :sequence, #digest = :digest, #pending = :receipt",
                "ConditionExpression": guard, "ExpressionAttributeNames": {"#sequence": "sequence", "#digest": "digest", "#pending": "pending"},
                "ExpressionAttributeValues": _attributes({":sequence": sequence,
                    ":digest": previous.digest if previous else None, ":receipt": receipt}),
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
            {"Put": {
                "TableName": self.table, "ConditionExpression": "attribute_not_exists(pk)",
                "Item": {**self._key(f"EVENT#{receipt}"), **_attributes({
                    "phase": "PENDING", "sequence": sequence + 1, "digest": None, "evidence": asdict(evidence),
                })}, "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
        ])

    def _advance(self, previous, evidence, head):
        receipt = evidence.deletion_receipt
        return self._transact([
            {"Update": {
                "TableName": self.table, "Key": self._key("HEAD"),
                "UpdateExpression": "SET #sequence = :next, #digest = :digest REMOVE #pending",
                "ConditionExpression": "#pending = :receipt AND #sequence = :previous AND #digest = :predecessor",
                "ExpressionAttributeNames": {"#sequence": "sequence", "#digest": "digest", "#pending": "pending"},
                "ExpressionAttributeValues": _attributes({
                    ":next": head.sequence, ":digest": head.digest, ":receipt": receipt,
                    ":previous": previous.sequence if previous else 0,
                    ":predecessor": previous.digest if previous else None,
                }), "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
            {"Update": {
                "TableName": self.table, "Key": self._key(f"EVENT#{receipt}"),
                "UpdateExpression": "SET #phase = :published, #digest = :digest, #fingerprint = :fingerprint REMOVE #evidence",
                "ConditionExpression": "#phase = :pending AND #sequence = :sequence AND #evidence = :evidence",
                "ExpressionAttributeNames": {"#sequence": "sequence", "#digest": "digest",
                                             "#phase": "phase", "#evidence": "evidence", "#fingerprint": "fingerprint"},
                "ExpressionAttributeValues": _attributes({
                    ":published": "PUBLISHED", ":pending": "PENDING", ":sequence": head.sequence,
                    ":digest": head.digest, ":evidence": asdict(evidence), ":fingerprint": audit_evidence_fingerprint(evidence),
                }), "ReturnValuesOnConditionCheckFailure": "NONE",
            }},
        ])

    def _finish(self, previous, evidence, sequence):
        if sequence != (previous.sequence if previous else 0) + 1:
            raise AuditDispatchRetry("audit cursor advanced before append")
        head = self.chain.append(previous=previous, evidence=evidence)
        if head.sequence != sequence:
            raise AuditDispatchConflict("audit storage acknowledged an unexpected sequence")
        if not self._advance(previous, evidence, head):
            confirmed = self._event(evidence.deletion_receipt)
            if confirmed != (audit_evidence_fingerprint(evidence), sequence, head):
                raise AuditDispatchRetry("audit cursor advanced during publication")
        return head

    def publish_completed(self, evidence: DeletionAuditEvidence) -> AuditChainHead:
        """Accept a stable completed event from the authorized completion path."""
        if not isinstance(evidence, DeletionAuditEvidence):
            raise ValueError("typed deletion completion evidence required")
        receipt = evidence.deletion_receipt
        current = self._event(receipt)
        if current is not None:
            stored, sequence, head = current
            if stored != (audit_evidence_fingerprint(evidence) if head is not None else evidence):
                raise AuditDispatchConflict("audit receipt already identifies different evidence")
            if head is not None:
                return head
            previous, pending = self._cursor()
            if pending != receipt:
                raise AuditDispatchRetry("audit cursor changed after reading evidence")
        else:
            previous, pending = self._cursor()
            if pending is not None or not self._reserve(previous, evidence):
                raise AuditDispatchRetry("resume the pending audit command before reserving another")
            sequence = (previous.sequence if previous else 0) + 1
        return self._finish(previous, evidence, sequence)

    def resume_pending(self) -> AuditChainHead | None:
        """Continue the stored append using only its durable command."""
        previous, pending = self._cursor()
        if pending is None:
            return None
        current = self._event(pending)
        if current is None:
            raise AuditDispatchConflict("audit cursor has no corresponding event")
        evidence, sequence, head = current
        return head if head is not None else self._finish(previous, evidence, sequence)
