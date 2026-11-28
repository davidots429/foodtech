"""Append and verify minimal deletion completion evidence in the Event Audit store."""

import base64
import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from botocore.exceptions import ClientError

_VERSION = 1
_MAX_SEQUENCE = 2**53 - 1
_MAX_RECORD_BYTES = 1024
_ROLES = ("WITHDRAWAL_WORKER", "DELETION_RECONCILER")
_FIELDS = {"event_id", "deletion_receipt", "target_type", "requested_at", "completed_at", "actor_role",
           "result", "policy_version"}


class AuditChainError(ValueError):
    """A stored record differs from the trusted sequence or expected retry."""


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) is not None


def _sequence(value):
    return type(value) is int and 1 <= value <= _MAX_SEQUENCE


def _canonical_uuid(value, *, require_random=False):
    try:
        parsed = UUID(value)
        return str(parsed) == value and (not require_random or parsed.version == 4)
    except (TypeError, AttributeError, ValueError):
        return False



def _receipt_message(request_id: str) -> bytes:
    if not _canonical_uuid(request_id):
        raise ValueError("valid deletion request required")
    return b"foodtech:deletion-audit:v1\x00" + request_id.encode("ascii")


def deletion_audit_receipt(request_id: str, *, receipt_key: bytes) -> str:
    """Derive a receipt under a dedicated audit key, never the storage or identity key."""
    if not isinstance(receipt_key, bytes) or len(receipt_key) < 32:
        raise ValueError("dedicated audit key required")
    return hmac.digest(receipt_key, _receipt_message(request_id), "sha256").hex()


class KmsDeletionAuditReceipt:
    """Use the fixed receipt HMAC key through the approved KMS client."""

    def __init__(self, client, *, account: str, key_arn: str):
        if (not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account)
                or not isinstance(key_arn, str) or not re.fullmatch(
                    rf"arn:aws:kms:ap-southeast-2:{account}:key/[a-f0-9]{{8}}(?:-[a-f0-9]{{4}}){{3}}-[a-f0-9]{{12}}",
                    key_arn)):
            raise ValueError("explicit same-account deletion receipt key ARN required")
        self.client, self.key_arn = client, key_arn

    def __call__(self, request_id: str) -> str:
        message = _receipt_message(request_id)
        response = self.client.generate_mac(KeyId=self.key_arn, MacAlgorithm="HMAC_SHA_256", Message=message)
        mac = response.get("Mac")
        if (response.get("KeyId") != self.key_arn or response.get("MacAlgorithm") != "HMAC_SHA_256"
                or not isinstance(mac, bytes) or len(mac) != 32):
            raise ValueError("invalid deletion audit receipt response")
        return mac.hex()


def _utc(value: str) -> str:
    when = datetime.fromisoformat(value)
    if when.utcoffset() != timezone.utc.utcoffset(when):
        raise ValueError("UTC audit timestamp required")
    return when.isoformat(timespec="microseconds").replace("+00:00", "Z")


@dataclass(frozen=True, repr=False)
class DeletionAuditEvidence:
    event_id: str
    deletion_receipt: str
    requested_at: str
    completed_at: str
    actor_role: str
    policy_version: str

    def __post_init__(self):
        if (not _canonical_uuid(self.event_id, require_random=True) or not _digest(self.deletion_receipt) or self.actor_role not in _ROLES
                or not isinstance(self.policy_version, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", self.policy_version)):
            raise ValueError("invalid deletion audit evidence")
        requested, completed = _utc(self.requested_at), _utc(self.completed_at)
        if completed < requested:
            raise ValueError("deletion completion precedes the request")
        object.__setattr__(self, "requested_at", requested)
        object.__setattr__(self, "completed_at", completed)


@dataclass(frozen=True)
class AuditChainHead:
    sequence: int
    digest: str = field(repr=False)

    def __post_init__(self):
        if not _sequence(self.sequence) or not _digest(self.digest):
            raise ValueError("invalid audit head")


def _record(sequence, previous_digest, evidence):
    if (not _sequence(sequence) or (sequence == 1 and previous_digest is not None)
            or (sequence > 1 and not _digest(previous_digest)) or not isinstance(evidence, DeletionAuditEvidence)):
        raise ValueError("invalid audit sequence, predecessor, or evidence")
    # Keys, string values and integer range are constrained to canonical JSON inputs.
    return json.dumps({"schema_version": _VERSION, "sequence": sequence, "previous_digest": previous_digest,
                       "evidence": {**asdict(evidence), "target_type": "ACCOUNT", "result": "COMPLETED"}},
                      separators=(",", ":"), sort_keys=True).encode("ascii")


def _decode(content, expected_sequence):
    try:
        record = json.loads(content)
        fields = record["evidence"]
        if (type(record["schema_version"]) is not int or record["schema_version"] != _VERSION
                or record["sequence"] != expected_sequence or set(fields) != _FIELDS
                or fields["target_type"] != "ACCOUNT" or fields["result"] != "COMPLETED"):
            raise ValueError
        evidence = DeletionAuditEvidence(**{key: value for key, value in fields.items()
                                           if key not in ("target_type", "result")})
        previous_digest = record["previous_digest"]
        if content != _record(record["sequence"], previous_digest, evidence):
            raise ValueError
        return previous_digest, evidence
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise AuditChainError("invalid stored audit record") from None


class DeletionAuditChain:
    """Store one serially assigned record per sequence in the reviewed development bucket.

    The caller retains the same sequence, predecessor and evidence until the
    append succeeds. A trusted head from outside S3 bounds verification.
    """

    def __init__(self, client, *, owner: str, storage_key_arn: str):
        if not isinstance(owner, str) or not re.fullmatch(r"[0-9]{12}", owner):
            raise ValueError("explicit development audit bucket owner required")
        key = rf"arn:aws:kms:ap-southeast-2:{owner}:key/(?:[a-f0-9]{{8}}(?:-[a-f0-9]{{4}}){{3}}-[a-f0-9]{{12}}|mrk-[a-f0-9]{{32}})"
        if not isinstance(storage_key_arn, str) or not re.fullmatch(key, storage_key_arn):
            raise ValueError("explicit same-account audit storage key required")
        self.client, self.storage_key_arn = client, storage_key_arn
        self.scope = {"Bucket": f"foodtech-event-audit-{owner}-dev", "ExpectedBucketOwner": owner}

    def _object(self, sequence):
        return {**self.scope, "Key": f"deletion/v1/{sequence:016d}.json"}

    def _check_storage(self, response):
        version = response.get("VersionId")
        if (not isinstance(version, str) or version in ("", "null") or response.get("DeleteMarker")
                or response.get("ServerSideEncryption") != "aws:kms"
                or response.get("SSEKMSKeyId") != self.storage_key_arn
                or response.get("BucketKeyEnabled", False) is not False):
            raise AuditChainError("audit object storage acknowledgement differs")

    def _read(self, sequence):
        response = self.client.get_object(**self._object(sequence))
        with response["Body"] as stream:
            self._check_storage(response)
            content = stream.read(_MAX_RECORD_BYTES + 1)
            if len(content) > _MAX_RECORD_BYTES or len(content) != response.get("ContentLength"):
                raise AuditChainError("invalid audit record size")
            return content

    def append(self, *, previous: AuditChainHead | None, evidence: DeletionAuditEvidence) -> AuditChainHead:
        if previous is not None and not isinstance(previous, AuditChainHead):
            raise ValueError("expected trusted audit predecessor")
        sequence = 1 if previous is None else previous.sequence + 1
        content = _record(sequence, previous.digest if previous else None, evidence)
        if previous is not None:
            current = self._read(previous.sequence)
            if hashlib.sha256(current).hexdigest() != previous.digest:
                raise AuditChainError("audit predecessor does not match trusted digest")
            _, last_evidence = _decode(current, previous.sequence)
            if (last_evidence.event_id == evidence.event_id
                    or last_evidence.deletion_receipt == evidence.deletion_receipt):
                raise AuditChainError("audit predecessor already records this evidence")
        digest = hashlib.sha256(content)
        try:
            response = self.client.put_object(
                **self._object(sequence), Body=content, IfNoneMatch="*", ContentType="application/json",
                ChecksumAlgorithm="SHA256", ChecksumSHA256=base64.b64encode(digest.digest()).decode("ascii"),
                ServerSideEncryption="aws:kms", SSEKMSKeyId=self.storage_key_arn, BucketKeyEnabled=False,
            )
        except ClientError as error:
            if (error.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "412")
                    or error.response.get("ResponseMetadata", {}).get("HTTPStatusCode") != 412):
                raise
            if self._read(sequence) != content:
                raise AuditChainError("audit sequence already contains different evidence") from None
        else:
            self._check_storage(response)
        return AuditChainHead(sequence, digest.hexdigest())

    def verify(self, expected: AuditChainHead, *, after: AuditChainHead | None = None) -> int:
        """Verify a retained range between trusted checkpoints."""
        if (not isinstance(expected, AuditChainHead)
                or (after is not None and (not isinstance(after, AuditChainHead) or after.sequence >= expected.sequence))):
            raise ValueError("invalid trusted audit verification range")
        first = 1 if after is None else after.sequence + 1
        previous = None if after is None else after.digest
        events, receipts = set(), set()
        for sequence in range(first, expected.sequence + 1):
            content = self._read(sequence)
            link, evidence = _decode(content, sequence)
            if link != previous or evidence.event_id in events or evidence.deletion_receipt in receipts:
                raise AuditChainError("audit chain has a broken link or repeated evidence")
            events.add(evidence.event_id)
            receipts.add(evidence.deletion_receipt)
            previous = hashlib.sha256(content).hexdigest()
        if previous != expected.digest:
            raise AuditChainError("audit tail does not match trusted digest")
        return expected.sequence - first + 1
