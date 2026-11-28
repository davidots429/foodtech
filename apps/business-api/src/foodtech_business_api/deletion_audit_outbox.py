"""Deliver a single durable deletion audit command by its opaque receipt."""

import re
from dataclasses import asdict

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from .deletion_audit_chain import AuditChainHead, DeletionAuditEvidence
from .deletion_audit_dispatch import audit_evidence_fingerprint

_OUTBOX = "OUTBOX#DELETION_AUDIT"


class AuditOutboxConflict(ValueError):
    """The named command or its acknowledgement could not be confirmed."""


def audit_outbox_key(receipt):
    if not isinstance(receipt, str) or not re.fullmatch(r"[a-f0-9]{64}", receipt):
        raise ValueError("explicit opaque audit receipt required")
    return {"pk": {"S": _OUTBOX}, "sk": {"S": f"RECEIPT#{receipt}"}}


def published_outbox_head(item, *, key, fingerprint=None):
    """Recognize a completed outbox acknowledgement with no retained body."""
    if not isinstance(item, dict) or set(item) != {*key, "state", "fingerprint", "sequence", "digest"}:
        return None
    if any(item.get(name) != value for name, value in key.items()) or item["state"] != {"S": "PUBLISHED"}:
        return None
    try:
        saved_fingerprint = item["fingerprint"]["S"]
        sequence = item["sequence"]["N"]
        if not re.fullmatch(r"[a-f0-9]{64}", saved_fingerprint) or not re.fullmatch(r"[1-9][0-9]{0,15}", sequence):
            return None
        if fingerprint is not None and saved_fingerprint != fingerprint:
            return None
        return AuditChainHead(int(sequence), item["digest"]["S"])
    except (KeyError, TypeError, ValueError):
        return None


class DeletionAuditOutbox:
    """Publish only evidence already written by the verified completion transaction."""

    def __init__(self, client, *, account, publisher):
        if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
            raise ValueError("explicit development account required")
        prefix = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/"
        if publisher.table != prefix + "foodtech-audit-dispatch-dev":
            raise ValueError("audit publisher belongs to a different coordination scope")
        self.client, self.publisher = client, publisher
        self.progress = prefix + "foodtech-deletion-progress-dev"

    def _read(self, key):
        return self.client.get_item(TableName=self.progress, Key=key, ConsistentRead=True).get("Item")

    def deliver(self, receipt: str) -> AuditChainHead:
        key = audit_outbox_key(receipt)
        item = self._read(key)
        previous = published_outbox_head(item, key=key)
        if previous is not None:
            return previous
        try:
            if (set(item) != {*key, "state", "evidence"} or item["state"] != {"S": "PENDING"}
                    or any(item.get(name) != value for name, value in key.items())):
                raise ValueError
            evidence = DeletionAuditEvidence(**TypeDeserializer().deserialize(item["evidence"]))
            if evidence.deletion_receipt != receipt:
                raise ValueError
        except (AttributeError, KeyError, TypeError, ValueError):
            raise AuditOutboxConflict("no matching pending audit command") from None

        head = self.publisher.publish_completed(evidence)
        if not isinstance(head, AuditChainHead):
            raise AuditOutboxConflict("publisher did not acknowledge an audit head")
        fingerprint = audit_evidence_fingerprint(evidence)
        try:
            self.client.update_item(
                TableName=self.progress, Key=key,
                UpdateExpression="SET #state = :published, #fingerprint = :fingerprint, "
                                 "#sequence = :sequence, #digest = :digest REMOVE #evidence",
                ConditionExpression="#state = :pending AND #evidence = :evidence",
                ExpressionAttributeNames={"#state": "state", "#sequence": "sequence", "#evidence": "evidence",
                                          "#fingerprint": "fingerprint", "#digest": "digest"},
                ExpressionAttributeValues={
                    ":published": {"S": "PUBLISHED"}, ":pending": {"S": "PENDING"},
                    ":fingerprint": {"S": fingerprint}, ":sequence": {"N": str(head.sequence)},
                    ":digest": {"S": head.digest}, ":evidence": TypeSerializer().serialize(asdict(evidence)),
                }, ReturnValues="NONE", ReturnValuesOnConditionCheckFailure="NONE",
            )
        except self.client.exceptions.ConditionalCheckFailedException:
            if published_outbox_head(self._read(key), key=key, fingerprint=fingerprint) != head:
                raise AuditOutboxConflict("the audit outbox acknowledgement changed") from None
        return head
