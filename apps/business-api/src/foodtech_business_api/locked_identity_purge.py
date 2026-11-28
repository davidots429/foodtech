"""Purge locked identity records after the other stores have been verified."""

import re
from dataclasses import dataclass, field
from uuid import UUID

from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from .subject_identity import valid_subject


class IdentityPurgeConflict(ValueError):
    """The deletion locks, proof, or final identity residual check did not match."""


@dataclass(frozen=True, repr=False)
class LockedIdentityPurgePlan:
    subject: str = field(repr=False)
    request_id: str = field(repr=False)
    vault_id: str = field(repr=False)
    capsule_locator: str = field(repr=False)
    auth_epoch: int
    vault_revision: int
    capsule_revision: int
    registry_version: int
    operational_proof_digest: str = field(repr=False)

    def __post_init__(self):
        try:
            if (not valid_subject(self.subject) or str(UUID(self.request_id)) != self.request_id
                    or str(UUID(self.vault_id)) != self.vault_id
                    or not re.fullmatch(r"[A-Za-z0-9_-]{43}", self.capsule_locator)
                    or not re.fullmatch(r"[a-f0-9]{64}", self.operational_proof_digest)
                    or any(type(value) is not int or not 1 <= value < 2**63 for value in
                           (self.auth_epoch, self.vault_revision, self.capsule_revision, self.registry_version))):
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise ValueError("valid locked identity purge plan required") from None


class LockedIdentityPurge:
    """Delete only the reviewed live identity links and their Capsule.

    The separate proof producer must verify the full operational store scope,
    including reuse fences and residuals, while the deletion lock is held.
    This adapter removes the live wrapped key with its own Capsule metadata and
    never destroys a shared KMS key or changes the Registry completion state.
    """

    def __init__(self, client, *, account):
        if not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account):
            raise ValueError("explicit development account required")
        prefix = f"arn:aws:dynamodb:ap-southeast-2:{account}:table/foodtech-"
        self.auth = prefix + "auth-sessions-dev"
        self.registry = prefix + "deletion-registry-dev"
        self.progress = prefix + "deletion-progress-dev"
        self.vault = prefix + "identity-vault-dev"
        self.capsule = prefix + "link-capsule-dev"
        self.client, self.serializer = client, TypeSerializer()

    def _encode(self, values):
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    def _scopes(self, plan):
        return {
            "auth": (self.auth, {"pk": f"USER#{plan.subject}"}),
            "registry": (self.registry, {"pk": "REGISTRY", "sk": f"REQ#{plan.request_id}"}),
            "proof": (self.progress, {"pk": f"OPERATIONAL_PROOF#{plan.request_id}", "sk": "VERIFIED"}),
            "vault": (self.vault, {"pk": plan.vault_id, "sk": "META"}),
            "capsule": (self.capsule, {"pk": plan.capsule_locator, "sk": "META"}),
            "receipt": (self.progress, {"pk": f"IDENTITY_PURGE#{plan.request_id}", "sk": "VERIFIED"}),
        }

    def _conditions(self, plan):
        return {
            "auth": {"suspended": True, "deletion_lock_request": plan.request_id, "epoch": plan.auth_epoch,
                     "vault_id": plan.vault_id},
            "registry": {"status": "DELETING", "request_id": plan.request_id, "version": plan.registry_version},
            "proof": {"state": "VERIFIED", "scope": "OPERATIONAL_STORES", "registry_version": plan.registry_version,
                      "proof_digest": plan.operational_proof_digest},
            "vault": {"state": "DELETION_LOCKED", "deletion_request_id": plan.request_id,
                      "revision": plan.vault_revision, "capsule_locator": plan.capsule_locator},
            "capsule": {"state": "DELETION_LOCKED", "deletion_request_id": plan.request_id,
                        "revision": plan.capsule_revision},
        }

    def _receipt(self, plan):
        return {"state": "PURGED", "registry_version": plan.registry_version,
                "operational_proof_digest": plan.operational_proof_digest}

    def _read(self, scopes, projections):
        reads = []
        for name, fields in projections.items():
            table, key = scopes[name]
            names = {f"#attr{index}": field for index, field in enumerate(sorted(set(key) | set(fields)))}
            reads.append({"Get": {"TableName": table, "Key": self._encode(key),
                                  "ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names}})
        rows = self.client.transact_get_items(TransactItems=reads).get("Responses")
        if not isinstance(rows, list) or len(rows) != len(reads):
            raise IdentityPurgeConflict("identity snapshot is incomplete")
        observed = {}
        for scope, row in zip(projections, rows, strict=True):
            item = row.get("Item")
            if item is not None and any(item.get(field) != value for field, value in self._encode(scopes[scope][1]).items()):
                raise IdentityPurgeConflict("identity snapshot differs from the reviewed scope")
            observed[scope] = item
        return observed

    def _check(self, scopes, group, fields):
        table, key = scopes[group]
        names = {f"#c{idx}": name for idx, name in enumerate(fields)}
        values = {f":c{idx}": val for idx, val in enumerate(fields.values())}
        return {"TableName": table, "Key": self._encode(key),
                "ConditionExpression": " AND ".join(f"{name} = {value}" for name, value in zip(names, values, strict=True)),
                "ExpressionAttributeNames": names, "ExpressionAttributeValues": self._encode(values),
                "ReturnValuesOnConditionCheckFailure": "NONE"}

    def _page(self, plan, limit):
        response = self.client.query(
            TableName=self.capsule, ConsistentRead=True, Limit=limit,
            KeyConditionExpression="pk = :locator",
            ExpressionAttributeValues=self._encode({":locator": plan.capsule_locator}),
            ProjectionExpression="pk, sk",
        )
        rows = response.get("Items")
        if not isinstance(rows, list) or len(rows) > limit:
            raise IdentityPurgeConflict("invalid identity residual page")
        names = []
        for row in rows:
            match = row.get("sk", {}).get("S")
            if (row.get("pk") != {"S": plan.capsule_locator} or not isinstance(match, str)
                    or not re.fullmatch(r"META|ENTRY#[A-Z][A-Z0-9_]{0,63}#[0-9]{4}-(?:0[1-9]|1[0-2])", match)
                    or match in names):
                raise IdentityPurgeConflict("unknown Capsule history prevents final purge")
            names.append(match)
        return names, bool(response.get("LastEvaluatedKey"))

    def _transact(self, items):
        try:
            self.client.transact_write_items(TransactItems=items)
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException" and any(
                reason.get("Code") == "ConditionalCheckFailed"
                for reason in exc.response.get("CancellationReasons", [])
            ):
                raise IdentityPurgeConflict("identity purge guard no longer matches") from None
            raise

    def _verify_purged(self, plan, scopes):
        expected_auth = {"suspended": True, "deletion_lock_request": plan.request_id, "epoch": plan.auth_epoch,
                         "identity_data_purged_request": plan.request_id}
        rows = self._read(scopes, {
            "auth": {*expected_auth, "vault_id"}, "vault": (), "capsule": (), "receipt": self._receipt(plan),
        })
        expected = self._encode({**scopes["auth"][1], **expected_auth})
        receipt = self._encode({**scopes["receipt"][1], **self._receipt(plan)})
        if (rows["auth"] != expected or rows["vault"] is not None or rows["capsule"] is not None or rows["receipt"] != receipt
                or self._page(plan, 1) != ([], False)):
            raise IdentityPurgeConflict("live identity absence or its receipt could not be confirmed")
        return {"state": "IDENTITY_PURGED"}

    def step(self, plan: LockedIdentityPurgePlan, *, limit: int):
        """Purge one bounded phase; repeat with the same plan after interruptions."""
        if not isinstance(plan, LockedIdentityPurgePlan) or type(limit) is not int or not 1 <= limit <= 25:
            raise ValueError("explicit identity plan and bounded Capsule page required")
        scopes = self._scopes(plan)
        fields = self._conditions(plan)
        snapshot = self._read(scopes, {**fields, "receipt": self._receipt(plan)})
        if snapshot["receipt"] is not None:
            return self._verify_purged(plan, scopes)
        if any(snapshot[name] != self._encode({**scopes[name][1], **wanted}) for name, wanted in fields.items()):
            raise IdentityPurgeConflict("locked identity or operational proof is unavailable")
        rows, truncated = self._page(plan, limit)
        guards = [{"ConditionCheck": self._check(scopes, name, fields[name])} for name in ("registry", "proof")]
        entries = [name for name in rows if name != "META"]
        if entries:
            guarded = [*guards, *({"ConditionCheck": self._check(scopes, name, fields[name])}
                                  for name in ("auth", "vault", "capsule"))]
            self._transact([*guarded, *({"Delete": {
                "TableName": self.capsule, "Key": self._encode({"pk": plan.capsule_locator, "sk": entry}),
                "ConditionExpression": "attribute_exists(pk) AND attribute_exists(sk)",
                "ReturnValuesOnConditionCheckFailure": "NONE",
            }} for entry in entries)])
            return {"state": "IN_PROGRESS", "entries_deleted": len(entries)}
        if truncated or rows != ["META"]:
            raise IdentityPurgeConflict("complete Capsule metadata-only inventory is required")

        update = self._check(scopes, "auth", fields["auth"])
        update["UpdateExpression"] = "SET identity_data_purged_request = :purged REMOVE vault_id"
        update["ExpressionAttributeValues"][":purged"] = {"S": plan.request_id}
        self._transact([*guards, {"Update": update},
                        {"Delete": self._check(scopes, "vault", fields["vault"])},
                        {"Delete": self._check(scopes, "capsule", fields["capsule"])},
                        {"Put": {"TableName": self.progress,
                                 "Item": self._encode({**scopes["receipt"][1], **self._receipt(plan)}),
                                 "ConditionExpression": "attribute_not_exists(pk)",
                                 "ReturnValuesOnConditionCheckFailure": "NONE"}}])
        return self._verify_purged(plan, scopes)
