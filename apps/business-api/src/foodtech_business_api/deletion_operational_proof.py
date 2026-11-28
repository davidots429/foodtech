"""Join the mandatory live-store residual checks under the same deletion fence."""

import hashlib
import json
import re
from uuid import UUID

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .deletion_completion import DeletionCompletionConflict, _completion_tables, _condition_failed

# This catalogue covers live stores. The final identity purge and isolated
# backup restore reconciliation have separate evidence.
OPERATIONAL_DOMAINS = (
    "ACTIVITY_AND_USAGE",
    "AI_CREDENTIALS_AND_CONSENT",
    "AI_EXECUTIONS_AND_CLAIM_CHECK",
    "AUTH_AND_SESSIONS",
    "BILLING",
    "COOKING_AND_EVALUATIONS",
    "LEARNING_CANDIDATES",
    "PROMPTS_AND_FEEDBACK",
    "SEARCH_CACHE_AND_EMBEDDINGS",
    "SOURCE_ACCESS",
)


class DeletionOperationalProofStore:
    """Publish the operational proof only from independently verified domain rows.

    Domain verifiers own checking residuals and writer coverage. The fence
    authority must keep the request closed through the remaining deletion
    phases and cannot release the fence while the registry is DELETING.
    """

    def __init__(self, client, *, account: str):
        self.registry, self.progress = _completion_tables(account)
        self.client, self.account, self.serializer = client, account, TypeSerializer()

    def _encode(self, values):
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    def _check(self, table, key, values):
        names = {f"#field{index}": field for index, field in enumerate(values)}
        operands = {f":value{index}": value for index, value in enumerate(values.values())}
        condition = " AND ".join(f"{name} = {operand}" for name, operand in zip(names, operands, strict=True))
        if table == self.registry:
            condition += " AND attribute_not_exists(reconciliation_hold_until)"
        return {"ConditionCheck": {
            "TableName": table, "Key": self._encode(key), "ConditionExpression": condition,
            "ExpressionAttributeNames": names, "ExpressionAttributeValues": self._encode(operands),
            "ReturnValuesOnConditionCheckFailure": "NONE",
        }}

    def record_verified(self, *, request_id: str, registry_version: int, policy_version: str) -> str:
        try:
            if (str(UUID(request_id)) != request_id or type(registry_version) is not int
                    or not 1 <= registry_version < 2**63 or not isinstance(policy_version, str)
                    or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", policy_version)):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise ValueError("explicit operational deletion scope required") from None

        names = ("WRITER_FENCE", *OPERATIONAL_DOMAINS)
        keys = tuple({"pk": f"DELETION_ATTESTATION#{name}#{request_id}", "sk": "VERIFIED"} for name in names)
        response = self.client.transact_get_items(TransactItems=[
            {"Get": {"TableName": self.progress, "Key": self._encode(key)}} for key in keys
        ])
        rows = response.get("Responses")
        if not isinstance(rows, list) or len(rows) != len(keys):
            raise DeletionCompletionConflict("operational deletion attestations are incomplete")

        common = {"registry_version": registry_version, "policy_version": policy_version}
        digests, conditions = {}, []
        for domain, key, row in zip(names, keys, rows, strict=True):
            item = row.get("Item") if isinstance(row, dict) else None
            attribute = item.get("verification_digest") if isinstance(item, dict) else None
            digest = attribute.get("S") if isinstance(attribute, dict) else None
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise DeletionCompletionConflict("operational deletion attestations are incomplete")
            values = {**common, "verification_digest": digest}
            if domain == "WRITER_FENCE":
                values["state"] = "HELD"
            else:
                values.update(state="VERIFIED", residual_count=0, writer_fence_digest=digests["WRITER_FENCE"])
            if item != self._encode({**key, **values}):
                raise DeletionCompletionConflict("operational deletion attestations do not match the held fence")
            digests[domain] = digest
            conditions.append(self._check(self.progress, key, values))

        payload = json.dumps({"schema": 1, "account": self.account, "request_id": request_id,
                              **common, "attestations": digests}, separators=(",", ":"), sort_keys=True).encode("ascii")
        proof_digest = hashlib.sha256(payload).hexdigest()
        proof_key = self._encode({"pk": f"OPERATIONAL_PROOF#{request_id}", "sk": "VERIFIED"})
        proof = {**proof_key, **self._encode({
            **common, "state": "VERIFIED", "scope": "OPERATIONAL_STORES", "proof_digest": proof_digest,
        })}
        registry = self._check(self.registry, {"pk": "REGISTRY", "sk": f"REQ#{request_id}"}, {
            "status": "DELETING", "request_id": request_id, "version": registry_version, "policy_version": policy_version,
        })
        try:
            self.client.transact_write_items(TransactItems=[registry, *conditions, {"Put": {
                "TableName": self.progress, "Item": proof, "ConditionExpression": "attribute_not_exists(pk)",
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }}])
        except ClientError as error:
            if not _condition_failed(error):
                raise
            existing = self.client.get_item(TableName=self.progress, Key=proof_key, ConsistentRead=True).get("Item")
            if existing != proof:
                raise DeletionCompletionConflict("operational deletion proof changed before publication") from None
        return proof_digest
