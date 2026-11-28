"""Read a separately verified writer fence for one locked deletion request."""

import re
from dataclasses import dataclass
from uuid import UUID

from .subject_identity import valid_subject


@dataclass(frozen=True)
class VerifiedWriterFence:
    registry_version: int
    policy_version: str
    verification_digest: str


class DeletionWriterFence:
    """Check the fence against the live Auth lock and Registry in one snapshot.

    The authority that records this fence must maintain it until the Registry
    leaves DELETING. A temporary worker pause is not sufficient evidence.
    """

    def __init__(self, progress_store):
        self.store = progress_store

    def held(self, *, subject: str, request_id: str) -> bool:
        return self.snapshot(subject=subject, request_id=request_id) is not None

    def snapshot(self, *, subject: str, request_id: str) -> VerifiedWriterFence | None:
        try:
            if not valid_subject(subject) or str(UUID(request_id)) != request_id:
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise ValueError("explicit writer fence scope required") from None

        keys = (
            {"pk": f"USER#{subject}"},
            {"pk": "REGISTRY", "sk": f"REQ#{request_id}"},
            {"pk": f"DELETION_ATTESTATION#WRITER_FENCE#{request_id}", "sk": "VERIFIED"},
        )
        store = self.store
        encode = store._encode
        result = store.client.transact_get_items(TransactItems=[
            {"Get": {"TableName": store.auth_table, "Key": encode(keys[0]),
                     "ProjectionExpression": "pk, suspended, deletion_lock_request"}},
            {"Get": {"TableName": store.registry_table, "Key": encode(keys[1]),
                     "ProjectionExpression": "pk, sk, #status, #version, policy_version, request_id, reconciliation_hold_until",
                     "ExpressionAttributeNames": {"#status": "status", "#version": "version"}}},
            {"Get": {"TableName": store.progress_table, "Key": encode(keys[2]),
                     "ProjectionExpression": "pk, sk, #state, registry_version, policy_version, verification_digest",
                     "ExpressionAttributeNames": {"#state": "state"}}},
        ])
        rows = result.get("Responses")
        if not isinstance(rows, list) or len(rows) != len(keys):
            return None
        items = [row.get("Item") if isinstance(row, dict) else None for row in rows]
        if any(not isinstance(item, dict) or any(item.get(name) != value for name, value in encode(key).items())
               for key, item in zip(keys, items, strict=True)):
            return None
        auth, registry, fence = items
        if (auth.get("suspended") != {"BOOL": True} or auth.get("deletion_lock_request") != {"S": request_id}
                or registry.get("status") != {"S": "DELETING"} or registry.get("request_id") != {"S": request_id}
                or "reconciliation_hold_until" in registry or fence.get("state") != {"S": "HELD"}):
            return None
        try:
            version = registry["version"]["N"]
            policy = registry["policy_version"]["S"]
            digest = fence["verification_digest"]["S"]
            valid = (re.fullmatch(r"[1-9][0-9]{0,18}", version) is not None and int(version) < 2**63
                    and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", policy) is not None
                    and re.fullmatch(r"[a-f0-9]{64}", digest) is not None
                    and fence["registry_version"] == registry["version"]
                    and fence["policy_version"] == registry["policy_version"])
        except (KeyError, TypeError, ValueError):
            return None
        return VerifiedWriterFence(int(version), policy, digest) if valid else None
