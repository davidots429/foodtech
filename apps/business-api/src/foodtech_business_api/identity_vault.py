"""Internal identity-to-Capsule linkage and guarded deletion snapshot.

The internal caller supplies the authenticated owner and current account epoch.
"""
from dataclasses import dataclass, field
from decimal import Decimal
from secrets import compare_digest
import time
from uuid import UUID, uuid4

from .subject_identity import valid_subject

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError, ConnectionClosedError, ReadTimeoutError

from .capsule_writer import CapsuleWriter
from .guarded_deletion import VaultSnapshot
from .account_withdrawal import (LEGACY_WITHDRAWAL_TRIAL_MARKER, SYNTHETIC_EXPIRY_MARKER,
                                 WithdrawalConflict, deleting_withdrawal)


_UNCERTAIN_COMMIT_CODES = {"InternalServerError", "TransactionCanceledException",
                           "TransactionInProgressException"}
_READINESS_AUTH_FIELDS = (
    "pk", "epoch", "suspended", "deletion_lock_request", "withdrawal_status",
    SYNTHETIC_EXPIRY_MARKER, LEGACY_WITHDRAWAL_TRIAL_MARKER, "vault_id",
)
_READINESS_VAULT_FIELDS = (
    "pk", "sk", "internal_user_id", "capsule_locator", "provision_request_id",
    "state", "revision", "deletion_request_id",
)
_READINESS_CAPSULE_FIELDS = ("pk", "sk", "state", "revision", "deletion_request_id")


class IdentityVaultConflict(Exception):
    pass


@dataclass(frozen=True)
class PreparedIdentity:
    subject: str = field(repr=False)
    request_id: str
    expected_epoch: int
    vault_id: str = field(repr=False)
    internal_id: str = field(repr=False)
    locator: str = field(repr=False)
    capsule_action: dict = field(repr=False)


class IdentityVault:
    def __init__(self, *, auth_table: str, vault_table: str, capsule_table: str,
                 approved_purposes: frozenset[str], client=None):
        tables = (auth_table, vault_table, capsule_table)
        if any(not isinstance(table, str) or not table for table in tables) or len(set(tables)) != 3:
            raise ValueError("separate identity tables are required")
        self.auth_table, self.vault_table, self.capsule_table = tables
        self.client = client or boto3.client("dynamodb", region_name="ap-southeast-2")
        self.capsule = CapsuleWriter(capsule_table, approved_purposes, client=self.client)
        self.serializer, self.deserializer = TypeSerializer(), TypeDeserializer()

    def _item(self, values: dict) -> dict:
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    @staticmethod
    def _identity(subject: str, request_id: str, epoch: int) -> None:
        try:
            if not valid_subject(subject) or str(UUID(request_id)) != request_id or \
                    type(epoch) is not int or not 0 <= epoch < 2**63 - 1:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid identity provisioning request") from None

    def prepare(self, *, authenticated_subject: str, request_id: str, expected_epoch: int) -> PreparedIdentity:
        """Generate random internal identifiers; nothing is persisted yet."""
        self._identity(authenticated_subject, request_id, expected_epoch)
        locator, action = self.capsule.create_action()
        return PreparedIdentity(authenticated_subject, request_id, expected_epoch, str(uuid4()), str(uuid4()),
                                locator, action)

    def commit(self, *, authenticated_subject: str, prepared: PreparedIdentity) -> None:
        """Link auth, random Vault record and Capsule in a single transaction."""
        self._commit(authenticated_subject, prepared, require_active=False)

    def _commit(self, authenticated_subject, prepared, *, require_active):
        if not isinstance(prepared, PreparedIdentity) or prepared.subject != authenticated_subject:
            raise ValueError("identity owner mismatch")
        self._identity(authenticated_subject, prepared.request_id, prepared.expected_epoch)
        try:
            if str(UUID(prepared.vault_id)) != prepared.vault_id or str(UUID(prepared.internal_id)) != prepared.internal_id or \
                    prepared.capsule_action != self.capsule.creation_action(prepared.locator):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("invalid prepared identity") from None
        vault = {"pk": prepared.vault_id, "sk": "META", "internal_user_id": prepared.internal_id,
                 "capsule_locator": prepared.locator, "provision_request_id": prepared.request_id,
                 "state": "ACTIVE", "revision": 1}
        condition = ("attribute_exists(pk) AND attribute_not_exists(vault_id) AND attribute_not_exists(deletion_lock_request) "
                     "AND (attribute_not_exists(suspended) OR suspended = :no)")
        update = "SET vault_id = :vault"
        values = {":vault": prepared.vault_id, ":no": False, ":expected": prepared.expected_epoch}
        if require_active:
            condition += (" AND #epoch = :expected AND (attribute_not_exists(withdrawal_status) "
                          "OR (withdrawal_status = :canceled AND suspended = :no))"
                          f" AND attribute_not_exists({SYNTHETIC_EXPIRY_MARKER})"
                          f" AND attribute_not_exists({LEGACY_WITHDRAWAL_TRIAL_MARKER})")
            values[":canceled"] = "CANCELED"
        else:
            update += ", #epoch = if_not_exists(#epoch, :zero)"
            condition += " AND ((attribute_not_exists(#epoch) AND :expected = :zero) OR #epoch = :expected)"
            values[":zero"] = 0
        auth_action = {"Update": {"TableName": self.auth_table,
                                  "Key": self._item({"pk": f"USER#{authenticated_subject}"}),
                                  "UpdateExpression": update,
                                  "ConditionExpression": condition,
                                  "ExpressionAttributeNames": {"#epoch": "epoch"},
                                  "ExpressionAttributeValues": self._item(values)}}
        vault_action = {"Put": {"TableName": self.vault_table, "Item": self._item(vault),
                                "ConditionExpression": "attribute_not_exists(pk) AND attribute_not_exists(sk)"}}
        capsule_action = prepared.capsule_action
        if require_active:
            auth_action["Update"]["ReturnValuesOnConditionCheckFailure"] = "NONE"
            vault_action = self._create_metadata(vault_action["Put"])
            capsule_action = self._create_metadata(capsule_action["Put"])
        self.client.transact_write_items(ClientRequestToken=prepared.request_id, TransactItems=[
            auth_action, vault_action, capsule_action,
        ])

    @staticmethod
    def _create_metadata(put):
        """Use attribute-scoped UpdateItem without replacing an existing row."""
        item = put["Item"]
        key = {field: item[field] for field in ("pk", "sk")}
        fields = [field for field in item if field not in key]
        names = {f"#field{i}": name for i, name in enumerate(fields)}
        values = {f":field{i}": item[name] for i, name in enumerate(fields)}
        assignments = [f"#field{i} = :field{i}" for i in range(len(fields))]
        return {"Update": {"TableName": put["TableName"], "Key": key,
                           "UpdateExpression": "SET " + ", ".join(assignments),
                           "ConditionExpression": put["ConditionExpression"],
                           "ExpressionAttributeNames": names, "ExpressionAttributeValues": values,
                           "ReturnValuesOnConditionCheckFailure": "NONE"}}

    def _read(self, table, key, *, fields=()):
        projection = {}
        if fields:
            names = {f"#read{index}": field for index, field in enumerate(fields)}
            projection = {"ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names}
        raw = self.client.get_item(TableName=table, Key=self._item(key), ConsistentRead=True, **projection).get("Item")
        if not raw:
            return None
        return {name: self.deserializer.deserialize(value) for name, value in raw.items()
                if not fields or name in fields}

    @staticmethod
    def _active_principal(value, subject, epoch):
        return (
            value is not None and value.get("pk") == f"USER#{subject}" and
            isinstance(value.get("epoch"), Decimal) and value["epoch"].is_finite() and value["epoch"] == epoch and
            value.get("suspended", False) is False and "deletion_lock_request" not in value and
            SYNTHETIC_EXPIRY_MARKER not in value and LEGACY_WITHDRAWAL_TRIAL_MARKER not in value and
            ("withdrawal_status" not in value or
             (value["withdrawal_status"] == "CANCELED" and value.get("suspended") is False))
        )

    def ensure_linked(self, *, authenticated_subject: str, expected_epoch: int) -> None:
        """Establish or verify a live account link, returning no private identifiers."""
        self._identity(authenticated_subject, str(UUID(int=0)), expected_epoch)
        principal = self._read(self.auth_table, {"pk": f"USER#{authenticated_subject}"},
                               fields=_READINESS_AUTH_FIELDS)
        if not self._active_principal(principal, authenticated_subject, expected_epoch):
            raise IdentityVaultConflict("identity linkage is unavailable or changed")
        if "vault_id" not in principal:
            prepared = self.prepare(authenticated_subject=authenticated_subject,
                                    request_id=str(uuid4()), expected_epoch=expected_epoch)
            try:
                self._commit(authenticated_subject, prepared, require_active=True)
            except ClientError as exc:
                if exc.response["Error"]["Code"] not in _UNCERTAIN_COMMIT_CODES:
                    raise
            except (ConnectionClosedError, ReadTimeoutError):
                pass
        # Read the committed winner even if its response or the prepared request was lost.
        _, internal_id = self._resolve(authenticated_subject, expected_epoch, None, require_active=True)
        internal_id[:] = b"\x00" * len(internal_id)

    def resolve_deletion(self, *, authenticated_subject: str, expected_epoch: int,
                         withdrawal_request_id: str | None = None) -> tuple[VaultSnapshot, bytearray]:
        """Resolve only one authenticated owner; reject changes or inaccessible records.

        The caller must verify the session, use a role scoped to that owner, and
        ensure every identity/Capsule writer respects locks and revisions.
        """
        self._identity(authenticated_subject, str(UUID(int=0)), expected_epoch)
        if withdrawal_request_id is not None:
            self._identity(authenticated_subject, withdrawal_request_id, expected_epoch)
        return self._resolve(authenticated_subject, expected_epoch, withdrawal_request_id, require_active=False)

    def _resolve(self, authenticated_subject, expected_epoch, withdrawal_request_id, *, require_active):
        auth_key = {"pk": f"USER#{authenticated_subject}"}
        auth_fields = _READINESS_AUTH_FIELDS if require_active else ()

        def valid_principal(value):
            if not value or "deletion_lock_request" in value or \
                    not isinstance(value.get("epoch"), Decimal) or not value["epoch"].is_finite() or \
                    value["epoch"] != expected_epoch or not isinstance(value.get("vault_id"), str):
                return False
            if require_active:
                return self._active_principal(value, authenticated_subject, expected_epoch)
            if withdrawal_request_id is not None:
                deleting_withdrawal(value, request_id=withdrawal_request_id, now=int(time.time()))
                return True
            return 'withdrawal_status' not in value and ("suspended" not in value or value["suspended"] is False)
        try:
            first = self._read(self.auth_table, auth_key, fields=auth_fields)
            if not valid_principal(first) or str(UUID(first["vault_id"])) != first["vault_id"]:
                raise ValueError
            vault = self._read(self.vault_table, {"pk": first["vault_id"], "sk": "META"},
                               fields=_READINESS_VAULT_FIELDS if require_active else ())
            if not vault or vault.get("pk") != first["vault_id"] or vault.get("sk") != "META" or \
                    vault.get("state") != "ACTIVE" or "deletion_request_id" in vault or \
                    str(UUID(vault.get("internal_user_id"))) != vault.get("internal_user_id"):
                raise ValueError
            if require_active and str(UUID(vault.get("provision_request_id"))) != vault["provision_request_id"]:
                raise ValueError
            locator = vault.get("capsule_locator")
            self.capsule._locator(locator)
            capsule = self._read(self.capsule_table, {"pk": locator, "sk": "META"},
                                 fields=_READINESS_CAPSULE_FIELDS if require_active else ())
            if not capsule or capsule.get("pk") != locator or capsule.get("sk") != "META" or \
                    capsule.get("state") != "ACTIVE" or "deletion_request_id" in capsule:
                raise ValueError
            for value in (vault.get("revision"), capsule.get("revision")):
                if not isinstance(value, Decimal) or not value.is_finite() or not 1 <= value < 2**63 - 1 or value != int(value):
                    raise ValueError
            last = self._read(self.auth_table, auth_key, fields=auth_fields)
            if not valid_principal(last) or last != first:
                raise ValueError
            return (VaultSnapshot(authenticated_subject, first["vault_id"], int(vault["revision"]), locator,
                                  int(capsule["revision"]), expected_epoch, withdrawal_request_id,
                                  int(first['withdrawal_requested_at']) if withdrawal_request_id else None,
                                  int(first['withdrawal_deadline']) if withdrawal_request_id else None),
                    bytearray(vault["internal_user_id"].encode("utf-8")))
        except (TypeError, ValueError, AttributeError, KeyError, ArithmeticError, WithdrawalConflict):
            raise IdentityVaultConflict("identity linkage is unavailable or changed") from None

    def verify_committed(self, *, authenticated_subject: str, prepared: PreparedIdentity) -> None:
        """Verify a lost response while the exact prepared request is still available.

        This is not durable provisioning recovery and does not grant access to the
        returned identity. Deletion locks or changed links fail closed.
        """
        if not isinstance(prepared, PreparedIdentity) or prepared.subject != authenticated_subject:
            raise ValueError("identity owner mismatch")
        snapshot, internal_id = self.resolve_deletion(authenticated_subject=authenticated_subject,
                                                      expected_epoch=prepared.expected_epoch)
        try:
            raw = self.client.get_item(TableName=self.vault_table,
                Key=self._item({"pk": snapshot.vault_id, "sk": "META"}), ConsistentRead=True).get("Item")
            if snapshot.vault_id != prepared.vault_id or snapshot.capsule_locator != prepared.locator or \
                    not compare_digest(internal_id, prepared.internal_id.encode("utf-8")) or not raw or \
                    raw.get("provision_request_id") != {"S": prepared.request_id} or \
                    raw.get("state") != {"S": "ACTIVE"} or \
                    raw.get("revision") != {"N": str(snapshot.vault_revision)} or \
                    raw.get("capsule_locator") != {"S": prepared.locator}:
                raise IdentityVaultConflict("identity linkage does not match the prepared request")
            later, later_id = self.resolve_deletion(authenticated_subject=authenticated_subject,
                                                    expected_epoch=prepared.expected_epoch)
            try:
                if later != snapshot or not compare_digest(internal_id, later_id):
                    raise IdentityVaultConflict("identity linkage changed during verification")
            finally:
                later_id[:] = b"\x00" * len(later_id)
        finally:
            internal_id[:] = b"\x00" * len(internal_id)
