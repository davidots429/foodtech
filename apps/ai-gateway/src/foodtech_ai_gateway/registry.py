"""Durable AI execution records and conditional limit reservations.

The table contains metadata only. Credential secret material belongs to the
separate encrypted credential vault and is never accepted here.
"""

import os
from base64 import b64encode
import re
from dataclasses import asdict
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
from importlib.resources import files
import json
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import boto3
from boto3.dynamodb.conditions import Attr, Key
from boto3.dynamodb.types import TypeSerializer

from .policy import (Budget, Consent, Credential, Execution, ExecutionSnapshot, Feature, GatewayPolicy,
                     LOCAL_FALLBACK_MODEL, Model, Tier, UNCONFIGURED_TIER1)
from .combi_read_handoff import ReceivedCombiReads
from .tonkatsu_read_handoff import ReceivedTonkatsuReads
from .tonkatsu_transaction_conditions import TonkatsuTransactionConditions
from .recipe_source_guard import BoundRecipeSourceGuard, DynamoRecipeSourceGuard
from .prior_history_conditions import DynamoPriorHistoryConditions
from .recipe_read_authorization import DynamoRecipeReadAuthorization
from .customer_chat_registry_keys import (CHAT_ACTIVE_POINTER, CHAT_EXECUTION_KIND, CHAT_EXECUTION_PREFIX,
                                          chat_active_partition)
from foodtech_contracts.combi_execution_binding import parse_combi_binding
from foodtech_contracts.tonkatsu_execution_binding import BINDING_SCHEMA, parse_tonkatsu_binding
from foodtech_contracts.combi_history_witness import history_integer


# The local inference deadline is 90 seconds. Recovery allows time for
# reservation delivery and settlement before competing for the execution.
CHAT_RECOVERY_SECONDS = 300
_CHAT_READ_ATTRIBUTES = json.loads(
    files("foodtech_contracts").joinpath("customer_chat_registry_read.json").read_text(encoding="utf-8"))


def _key(kind: str, identifier: str) -> dict[str, str]:
    if not identifier or len(identifier) > 256:
        raise ValueError("record identifier must contain 1-256 characters")
    return {"pk": f"{kind}#{identifier}", "sk": "META"}


def _chat_marker(tenant_id: str) -> dict[str, str]:
    return {"pk": chat_active_partition(tenant_id), "sk": CHAT_ACTIVE_POINTER}


def _valid_epoch(value) -> bool:
    return type(value) is int and 0 <= value < 2**63


def _canonical_uuid(value) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", value) is not None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _transaction_binary(value: object) -> str:
    if isinstance(value, (bytes, bytearray)):
        return b64encode(value).decode("ascii")
    raise TypeError(f"unsupported DynamoDB transaction value: {type(value).__name__}")


def _transaction_token(table: str, operation: str, identifier: str, items: list[dict]) -> str:
    encoded = json.dumps(items, sort_keys=True, separators=(",", ":"), default=_transaction_binary)
    digest = hashlib.sha256(encoded.encode()).hexdigest()
    return str(uuid5(NAMESPACE_URL, f"{table}:{operation}:{identifier}:{digest}"))


def _model_fields(value: Model) -> dict[str, Any]:
    fields = asdict(value)
    fields["tier"] = value.tier.value
    for name in ("approved_at", "activated_at"):
        fields[name] = _iso(fields[name])
    return fields


def _model_review_key(model_id: str, revision: int) -> dict[str, str]:
    if type(revision) is not int or not 1 <= revision < 2**63:
        raise ValueError("invalid custom model revision")
    return {**_key("MODELREVIEW", model_id), "sk": f"REVISION#{revision:019d}"}


def _model_review_digest(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{64}", value) is None:
        raise ValueError("a lowercase SHA-256 digest is required")
    return value


def _time(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class RegistryConflict(Exception):
    """A record changed or a hard limit was exhausted during reservation."""


class ExternalDispatchRejected(RegistryConflict):
    """A current authorization check explicitly rejected a new outbound claim."""


class DynamoRegistry:
    def __init__(self, table_name: str, period: str, *, resource: Any = None,
                 client: Any = None, local_models: set[str] | None = None, auth_table: str | None = None,
                 claim_worker: bool = False, customer_chat_only: bool = False):
        if not table_name or len(period) != 7 or period[4] != "-" or not period[:4].isdigit() or \
                not period[5:].isdigit() or not 1 <= int(period[5:]) <= 12:
            raise ValueError("table name and YYYY-MM budget period are required")
        self.table_name = table_name
        self.auth_table = auth_table or os.getenv("FOODTECH_AUTH_TABLE", "")
        self.require_principal = os.getenv('FOODTECH_PRINCIPAL_PROVISIONING_ENABLED', 'false') == 'true'
        self.period = period
        self.resource = resource or boto3.resource("dynamodb")
        self.table = self.resource.Table(table_name)
        # Transactions use the low-level client, so every AttributeValue is
        # serialized exactly once below. The resource client auto-marshals.
        self.client = client or boto3.client("dynamodb")
        self.serializer = TypeSerializer()
        self.local_models = local_models or set()
        self._claim_worker = claim_worker
        self._customer_chat_only = customer_chat_only
        self._request_versions: ContextVar[dict[str, int] | None] = ContextVar(
            "ai_registry_read_versions", default=None)

    def begin_request(self) -> None:
        self._request_versions.set({})

    @property
    def _read_versions(self) -> dict[str, int]:
        versions = self._request_versions.get()
        if versions is None:
            versions = {}
            self._request_versions.set(versions)
        return versions

    def _get(self, kind: str, identifier: str) -> dict[str, Any] | None:
        key = self._execution_key(identifier) if kind == "EXEC" else _key(kind, identifier)
        if self._customer_chat_only:
            scope = ("TENANT_LIMIT" if "#TENANT#" in identifier else "SHARED_LIMIT") if kind == "LIMIT" else kind
            if scope not in {"EXEC", "MODEL", "TENANT_LIMIT", "SHARED_LIMIT"}:
                raise RegistryConflict("record is outside the customer chat registry scope")
            item = self._chat_get_item(key, scope)
            if kind == "EXEC" and item and item.get("chat_auth_epoch") is None:
                return None
        else:
            item = self.table.get_item(Key=key, ConsistentRead=True).get("Item")
        if item:
            self._read_versions[key["pk"]] = int(item["version"])
        return item

    def _execution_key(self, identifier: str) -> dict[str, str]:
        return _key(CHAT_EXECUTION_KIND if self._customer_chat_only else "EXEC", identifier)

    def _chat_get_item(self, key: dict[str, str], scope: str) -> dict[str, Any] | None:
        names = {f"#a{index}": attribute for index, attribute in enumerate(_CHAT_READ_ATTRIBUTES[scope])}
        return self.table.get_item(Key=key, ConsistentRead=True, ProjectionExpression=", ".join(names),
                                   ExpressionAttributeNames=names).get("Item")

    def snapshot_versions(self) -> dict[str, int]:
        return dict(self._read_versions)

    def _put_new(self, kind: str, identifier: str, fields: dict[str, Any]) -> None:
        item = {**_key(kind, identifier), **fields, "version": 1}
        self.table.put_item(Item=item, ConditionExpression=Attr("pk").not_exists())

    def _create_worker_record(self, key: dict[str, str], fields: dict[str, Any]) -> dict:
        names = {}
        values = {}
        assignments = []
        for index, (field, value) in enumerate(fields.items()):
            name, placeholder = f"#field{index}", f":value{index}"
            names[name] = field
            values[placeholder] = value
            assignments.append(f"{name} = {placeholder}")
        return {"Update": {"TableName": self.table_name, "Key": self._av(key),
            "ConditionExpression": "attribute_not_exists(pk)",
            "UpdateExpression": "SET " + ", ".join(assignments),
            "ExpressionAttributeNames": names, "ExpressionAttributeValues": self._av(values),
            "ReturnValuesOnConditionCheckFailure": "NONE"}}

    def new_result_write(self, execution_id: str, fields: dict[str, Any]) -> dict:
        key = {**self._execution_key(execution_id), "sk": "RESULT"}
        if self._claim_worker:
            return self._create_worker_record(key, fields)
        return {"Put": {"TableName": self.table_name, "Item": self._av({**key, **fields}),
            "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}}

    def _put_tenant_new(self, kind: str, identifier: str, fields: dict[str, Any], tenant: str, *,
                        expected_epoch: int | None = None) -> None:
        key = _key(kind, identifier)
        item = {**key, **fields, "version": 1}
        if self._customer_chat_only and kind == "LIMIT":
            write = self._create_worker_record(key, {**fields, "version": 1})
        else:
            write = {"Put": {"TableName": self.table_name, "Item": self._av(item),
                             "ConditionExpression": "attribute_not_exists(pk)"}}
        try:
            self.client.transact_write_items(TransactItems=[
                self._active_tenant_guard(tenant, expected_epoch=(
                    parse_combi_binding(fields['combi_binding']).auth_epoch
                    if fields.get('combi_binding') is not None else expected_epoch)),
                write,
            ], ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("tenant unavailable or record already exists") from error

    def create_execution(self, value: Execution) -> None:
        if value.estimated_cost_usd < 0:
            raise ValueError("estimated cost must be nonnegative")
        if self._customer_chat_only != (value.chat_auth_epoch is not None):
            raise RegistryConflict("execution belongs to another registry scope")
        fields = asdict(value)
        fields["feature"] = value.feature.value
        fields["state"] = "PENDING"
        if value.chat_auth_epoch is None:
            fields.pop("chat_auth_epoch")
        self._put_tenant_new(CHAT_EXECUTION_KIND if self._customer_chat_only else "EXEC",
                             value.execution_id, fields, value.tenant_id,
                             expected_epoch=value.chat_auth_epoch)

    def create_tonkatsu_execution(self, conditions: TonkatsuTransactionConditions, *, model_id: str) -> Execution:
        """Create a guarded pending row. Usage is charged only during reservation."""
        if (
            type(conditions) is not TonkatsuTransactionConditions
            or conditions.execution_table != self.table_name or conditions.auth != self.auth_table
            or conditions.scope.execution_version != 1 or not isinstance(model_id, str)
            or not 1 <= len(model_id) <= 128 or model_id == UNCONFIGURED_TIER1
        ):
            raise ValueError("fryer creation scope unavailable")
        scope = conditions.scope
        owner = scope.history.history.owner
        current, prior = scope.binding.current, scope.binding.prior
        execution = Execution(scope.execution_id, owner, Feature.RECIPE_CORRECTION,
            model_id, None, "SYNTHETIC", Decimal(0), job_id=current.job_id, job_version=current.job_version,
            prior_job_id=prior.job_id, prior_job_version=prior.job_version)
        self.begin_request()
        decision = GatewayPolicy(self).authorize_tonkatsu_creation(execution)
        if not decision.allowed or decision.model_id != model_id:
            raise RegistryConflict("fryer model or execution limits unavailable")
        item = {**_key("EXEC", scope.execution_id), **asdict(execution),
            "feature": execution.feature.value, "state": "PENDING", "version": 1,
            "tonkatsu_binding": {"schema_version": BINDING_SCHEMA, **asdict(scope.binding)}}
        limit_ids = (self._limit_id("TENANT", owner), self._limit_id("PROVIDER", "ollama"),
                     self._limit_id("PROJECT", "GLOBAL"))
        checks = [*conditions.source_checks(), self._condition("MODEL", model_id),
                  *(self._condition("LIMIT", key) for key in limit_ids)]
        items = [*checks, {"Put": {"TableName": self.table_name, "Item": self._av(item),
            "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}}]
        try:
            self.client.transact_write_items(TransactItems=items, ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("fryer execution inputs changed") from error
        return execution

    def create_model(self, value: Model) -> None:
        if value.model_id == UNCONFIGURED_TIER1:
            raise ValueError("reserved request marker is not a model")
        if value.custom is not False:
            raise ValueError("custom models require trial registration")
        self._put_new("MODEL", value.model_id, _model_fields(value))

    def register_custom_model(self, value: Model, *, artifact_sha256: str, actor: str) -> int:
        """Record one immutable candidate artifact under a new model identifier."""
        self._check_model_review_scope()
        if (not isinstance(value.model_id, str)
                or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}", value.model_id) is None
                or value.model_id in {LOCAL_FALLBACK_MODEL, UNCONFIGURED_TIER1}
                or value.custom is not True or value.state != "TRIAL"
                or value.regression_passed is not False
                or any(field is not None for field in (value.approved_at, value.approved_by, value.activated_at))):
            raise ValueError("a new unapproved trial model is required")
        if (not isinstance(value.tier, Tier) or type(value.local) is not bool
                or value.provider not in {"ollama", "openai", "google", "anthropic"}
                or value.local != (value.provider == "ollama")):
            raise ValueError("invalid custom model provider or tier")
        current = {**_key("MODEL", value.model_id), **_model_fields(value), "version": 1,
                   "review_schema": 1, "artifact_sha256": _model_review_digest(artifact_sha256)}
        return self._write_model_review(current, actor=actor, changed_at=_iso(datetime.now(timezone.utc)))

    def record_custom_model_regression(self, model_id: str, *, expected_version: int, actor: str,
                                       artifact_sha256: str, criteria_sha256: str,
                                       evidence_sha256: str, passed: bool) -> int:
        """Record one assessment. An unsuccessful candidate requires a new registration."""
        artifact = _model_review_digest(artifact_sha256)
        criteria = _model_review_digest(criteria_sha256)
        evidence = _model_review_digest(evidence_sha256)
        if type(passed) is not bool:
            raise ValueError("a boolean regression result is required")
        current = self._custom_model_for_review(model_id, expected_version, "TRIAL")
        if current["artifact_sha256"] != artifact:
            raise RegistryConflict("regression evidence belongs to a different model artifact")
        return self._write_model_review({**current, "version": expected_version + 1,
            "state": "REGRESSION_PASSED" if passed else "REGRESSION_FAILED", "regression_passed": passed,
            "regression_criteria_sha256": criteria, "regression_evidence_sha256": evidence},
            actor=actor, changed_at=_iso(datetime.now(timezone.utc)), previous=current)

    def approve_custom_model(self, model_id: str, *, expected_version: int, reviewer: str) -> int:
        """Record the decision of a reviewer authenticated by the calling boundary."""
        current = self._custom_model_for_review(model_id, expected_version, "REGRESSION_PASSED")
        _model_review_digest(current.get("regression_criteria_sha256"))
        _model_review_digest(current.get("regression_evidence_sha256"))
        if current.get("regression_passed") is not True:
            raise RegistryConflict("passed regression evidence is required for approval")
        now = _iso(datetime.now(timezone.utc))
        return self._write_model_review({**current, "version": expected_version + 1, "state": "APPROVED",
            "approved_by": reviewer, "approved_at": now}, actor=reviewer, changed_at=now, previous=current)

    def activate_custom_model(self, model_id: str, *, expected_version: int, reviewer: str) -> int:
        """Record activation for the reviewed revision, pending runtime artifact pinning."""
        current = self._custom_model_for_review(model_id, expected_version, "APPROVED")
        _model_review_digest(current.get("regression_criteria_sha256"))
        _model_review_digest(current.get("regression_evidence_sha256"))
        if current.get("regression_passed") is not True or not current.get("approved_by") or not current.get("approved_at"):
            raise RegistryConflict("explicit approval of passed evidence is required for activation")
        now = _iso(datetime.now(timezone.utc))
        # The dispatcher only accepts ACTIVE. A provider alias alone cannot enforce the reviewed digest.
        return self._write_model_review({**current, "version": expected_version + 1,
            "state": "ACTIVATION_RECORDED", "activated_at": now}, actor=reviewer, changed_at=now, previous=current)

    def custom_model_review_revision(self, model_id: str, revision: int) -> dict[str, Any] | None:
        self._check_model_review_scope()
        return self.table.get_item(Key=_model_review_key(model_id, revision), ConsistentRead=True).get("Item")

    def _check_model_review_scope(self) -> None:
        if self._customer_chat_only or self._claim_worker:
            raise RegistryConflict("record is outside the execution registry scope")

    def _custom_model_for_review(self, model_id: str, expected_version: int, state: str) -> dict[str, Any]:
        self._check_model_review_scope()
        _model_review_key(model_id, expected_version)
        current = self._get("MODEL", model_id)
        if (not current or current.get("review_schema") != 1 or current.get("custom") is not True
                or current.get("model_id") != model_id
                or current.get("version") != expected_version or current.get("state") != state):
            raise RegistryConflict("custom model review revision or state changed")
        _model_review_digest(current.get("artifact_sha256"))
        return current

    def _write_model_review(self, current: dict[str, Any], *, actor: str, changed_at: str,
                            previous: dict[str, Any] | None = None) -> int:
        if not isinstance(actor, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", actor) is None:
            raise ValueError("an opaque review actor identifier is required")
        revision = current["version"]
        model_id = current["model_id"]
        history = {**current, **_model_review_key(model_id, revision),
                   "changed_by": actor, "changed_at": changed_at}
        put = {"TableName": self.table_name, "Item": self._av(current),
               "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}
        if previous is not None:
            put.update(ConditionExpression="#version = :version AND #state = :state AND "
                           "review_schema = :schema AND artifact_sha256 = :artifact",
                       ExpressionAttributeNames={"#version": "version", "#state": "state"},
                       ExpressionAttributeValues=self._av({":version": previous["version"],
                           ":state": previous["state"], ":schema": previous["review_schema"],
                           ":artifact": previous["artifact_sha256"]}))
        items = [{"Put": put}, {"Put": {"TableName": self.table_name, "Item": self._av(history),
            "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}}]
        try:
            self.client.transact_write_items(TransactItems=items,
                ClientRequestToken=_transaction_token(self.table_name, "custom-model-review", model_id, items))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("custom model review did not commit") from error
        return revision

    def create_credential(self, value: Credential, *, vault_ref: str) -> None:
        if not vault_ref or not vault_ref.startswith("vault:"):
            raise ValueError("an encrypted vault reference is required")
        fields = asdict(value)
        fields["expires_at"] = _iso(value.expires_at)
        fields["vault_ref"] = vault_ref
        self._put_tenant_new("CREDENTIAL", value.credential_id, fields, value.tenant_id)

    def create_consent(self, value: Consent) -> None:
        if not value.consented_at.tzinfo:
            raise ValueError("consent time must have a timezone")
        fields = asdict(value)
        fields["consented_at"] = _iso(value.consented_at)
        self._put_tenant_new("CONSENT", value.consent_id, fields, value.tenant_id)

    def create_quote(self, quote_id: str, fields: dict[str, Any]) -> None:
        self._put_tenant_new("QUOTE", quote_id, {**fields, "state": "OPEN"}, fields.get("tenant_id"))

    def quote(self, quote_id: str) -> dict[str, Any] | None:
        return self._get("QUOTE", quote_id)

    def confirm_quote(self, quote: dict[str, Any], consent: Consent, execution: Execution, *,
                      expected_epoch: int | None = None, queued_claim=None) -> None:
        """Consume a preview and create its consent and execution atomically."""
        if quote["quote_id"] != consent.consent_id or quote["execution_id"] != execution.execution_id or \
                quote["tenant_id"] != execution.tenant_id or consent.tenant_id != execution.tenant_id or \
                consent.execution_id != execution.execution_id or \
                quote["model_id"] != execution.model_id or quote["credential_id"] != execution.credential_id or \
                quote["estimated_cost_usd"] != execution.estimated_cost_usd:
            raise ValueError("quote and execution do not match")
        quote_key = _key("QUOTE", quote["quote_id"])
        quote_version = self._read_versions.get(quote_key["pk"])
        if quote_version is None:
            raise RegistryConflict("quote was not read consistently")
        consent_fields = asdict(consent)
        consent_fields["consented_at"] = _iso(consent.consented_at)
        execution_fields = asdict(execution)
        execution_fields["feature"] = execution.feature.value
        execution_fields["state"] = "PENDING"
        now = int(datetime.now(timezone.utc).timestamp())
        if queued_claim is not None:
            from .claim_check import ClaimReference, MAX_RETENTION_SECONDS

            reference, _ = queued_claim
            if (not isinstance(reference, ClaimReference) or reference.job_id != execution.execution_id
                    or type(expected_epoch) is not int or not now < reference.expires_at <= now + MAX_RETENTION_SECONDS):
                raise RegistryConflict("invalid queued execution confirmation")
            execution_fields.update(claim_reference=asdict(reference), claim_auth_epoch=expected_epoch)
        items = [self._active_tenant_guard(execution.tenant_id, expected_epoch=(
                    execution.combi_binding.auth_epoch if execution.combi_binding else expected_epoch)),
                 {"Update": {"TableName": self.table_name, "Key": self._av(quote_key),
                  "UpdateExpression": "SET #s = :used, #v = #v + :one",
                  "ConditionExpression": "#s = :open AND #v = :v AND expires > :now AND tenant_id = :tenant",
                  "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
                  "ExpressionAttributeValues": self._av({":used": "USED", ":open": "OPEN",
                                                         ":one": 1, ":v": quote_version,
                                                         ":now": now, ":tenant": execution.tenant_id})}},
                 {"Put": {"TableName": self.table_name,
                          "Item": self._av({**_key("CONSENT", consent.consent_id),
                                            **consent_fields, "version": 1}),
                          "ConditionExpression": "attribute_not_exists(pk)"}},
                 {"Put": {"TableName": self.table_name,
                          "Item": self._av({**_key("EXEC", execution.execution_id),
                                            **execution_fields, "version": 1}),
                          "ConditionExpression": "attribute_not_exists(pk)"}}]
        for kind, identifier in (("MODEL", execution.model_id),
                                 ("CREDENTIAL", execution.credential_id)):
            items.append(self._condition(kind, identifier))
        if queued_claim is not None:
            items.append(queued_claim[1])
        try:
            token = _transaction_token(self.table_name, "confirm", quote["quote_id"], items)
            self.client.transact_write_items(TransactItems=items, ClientRequestToken=token)
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("quote expired, changed or already used") from error

    def confirm_local_downgrade(self, quote: dict[str, Any], consent: Consent, execution: Execution) -> None:
        """Consume one local downgrade notice and atomically create consent and execution."""
        if quote.get("purpose") != "LOCAL_RECIPE_DOWNGRADE" or quote.get("quote_id") != consent.consent_id or \
                quote.get("execution_id") != execution.execution_id or quote.get("tenant_id") != execution.tenant_id or \
                consent.tenant_id != execution.tenant_id or consent.execution_id != execution.execution_id or \
                consent.parent_execution_id != execution.parent_execution_id or \
                quote.get("parent_execution_id") != execution.parent_execution_id or \
                quote.get("job_id") != execution.job_id or quote.get("job_version") != execution.job_version or \
                quote.get("comparison_id") != execution.comparison_id or \
                quote.get("prior_job_id") != execution.prior_job_id or quote.get("prior_job_version") != execution.prior_job_version or \
                quote.get("jeyuk_source_revision") != execution.jeyuk_source_revision or \
                quote.get("prior_source_revision") != execution.prior_source_revision or \
                parse_combi_binding(quote.get('combi_binding')) != execution.combi_binding or \
                not execution.parent_execution_id or execution.parent_execution_id == execution.execution_id or \
                consent.model_id != execution.model_id or quote.get("model_id") != execution.model_id or \
                execution.feature != Feature.RECIPE_CORRECTION or execution.downgrade_consent_id != consent.consent_id or \
                consent.kind != "TIER_DOWNGRADE" or consent.quality_warning_acknowledged is not True or \
                consent.notice_version != quote.get("notice_version") or not consent.consented_at.tzinfo or \
                consent.transmission_location != "LOCAL" or consent.estimated_cost_usd != Decimal("0") or \
                execution.estimated_cost_usd != Decimal("0") or execution.credential_id is not None:
            raise ValueError("downgrade notice and execution do not match")
        quote_key = _key("QUOTE", quote["quote_id"])
        quote_version = self._read_versions.get(quote_key["pk"])
        if quote_version is None:
            raise RegistryConflict("notice was not read consistently")
        consent_fields = asdict(consent)
        consent_fields["consented_at"] = _iso(consent.consented_at)
        execution_fields = asdict(execution)
        execution_fields["feature"] = execution.feature.value
        execution_fields["state"] = "PENDING"
        items = [self._active_tenant_guard(execution.tenant_id, expected_epoch=(
                    execution.combi_binding.auth_epoch if execution.combi_binding else None)),
                 {"Update": {"TableName": self.table_name, "Key": self._av(quote_key),
                  "UpdateExpression": "SET #s = :used, #v = #v + :one",
                  "ConditionExpression": "#s = :open AND #v = :v AND expires > :now AND tenant_id = :tenant",
                  "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
                  "ExpressionAttributeValues": self._av({":used": "USED", ":open": "OPEN", ":one": 1,
                    ":v": quote_version, ":now": int(datetime.now(timezone.utc).timestamp()), ":tenant": execution.tenant_id})}},
                 {"Put": {"TableName": self.table_name,
                          "Item": self._av({**_key("CONSENT", consent.consent_id), **consent_fields, "version": 1}),
                          "ConditionExpression": "attribute_not_exists(pk)"}},
                 {"Put": {"TableName": self.table_name,
                          "Item": self._av({**_key("EXEC", execution.execution_id), **execution_fields, "version": 1}),
                          "ConditionExpression": "attribute_not_exists(pk)"}}]
        required = {_key("EXEC", execution.parent_execution_id)["pk"], _key("MODEL", execution.model_id)["pk"]}
        if not required.issubset(self._read_versions):
            raise RegistryConflict("parent or target model was not checked")
        if quote.get("source_model_id") == UNCONFIGURED_TIER1:
            items.append({"ConditionCheck": {"TableName": self.table_name,
                          "Key": self._av(_key("MODEL", UNCONFIGURED_TIER1)),
                          "ConditionExpression": "attribute_not_exists(pk)"}})
        for pk in self.snapshot_versions():
            if pk != quote_key["pk"]:
                kind, identifier = pk.split("#", 1)
                items.append(self._condition(kind, identifier))
        try:
            self.client.transact_write_items(TransactItems=items, ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("notice expired, changed or already used") from error

    def create_limit(self, scope: str, identifier: str, remaining_usd: Decimal,
                     *, calls_remaining: int | None = None) -> None:
        if scope not in {"TENANT", "PROVIDER", "PROJECT"} or remaining_usd < 0 or \
                (calls_remaining is not None and calls_remaining < 0):
            raise ValueError("invalid limit")
        fields: dict[str, Any] = {"remaining_usd": remaining_usd, "period": self.period}
        if calls_remaining is not None:
            fields["calls_remaining"] = calls_remaining
        if scope == "TENANT":
            self._put_tenant_new("LIMIT", f"{self.period}#{scope}#{identifier}", fields, identifier)
        else:
            self._put_new("LIMIT", f"{self.period}#{scope}#{identifier}", fields)

    def ensure_trial_tenant_limit(self, tenant_id: str, remaining_usd: Decimal, calls: int, *,
                                  expected_epoch: int | None = None) -> None:
        """Create an absent monthly tenant limit once; never refill or overwrite it."""
        if (not tenant_id or not remaining_usd.is_finite() or remaining_usd < 0 or
                isinstance(calls, bool) or not isinstance(calls, int) or calls < 1):
            raise ValueError("invalid free-trial limit")
        if self._customer_chat_only and (remaining_usd != 0 or not _valid_epoch(expected_epoch)):
            raise ValueError("dedicated customer chat requires a zero-cost authenticated allowance")
        identifier = f"{self.period}#TENANT#{tenant_id}"
        try:
            self._put_tenant_new("LIMIT", identifier, {"remaining_usd": remaining_usd, "period": self.period,
                                                      "calls_remaining": calls, "origin": "FREE_TRIAL"}, tenant_id,
                                 expected_epoch=expected_epoch)
        except RegistryConflict:
            # Only an already-present limit may be treated as an idempotent replay.
            if self._get("LIMIT", identifier) is None:
                raise

    def execution(self, execution_id: str) -> Execution | None:
        item = self._get("EXEC", execution_id)
        if not item or item.get("tonkatsu_binding") is not None:
            return None
        return self._execution_from_item(item)

    @staticmethod
    def _execution_from_item(item: dict, *, verified_fryer=False) -> Execution:
        if item.get("tonkatsu_binding") is not None and not verified_fryer:
            raise RegistryConflict("fryer execution requires its dedicated guarded path")
        fields = {name: item.get(name) if name in {"job_id", "job_version", "comparison_id", "prior_job_id", "prior_job_version", "jeyuk_source_revision", "prior_source_revision", "combi_binding", "chat_auth_epoch"} else item[name]
                  for name in Execution.__dataclass_fields__}
        for name in ("job_version", "prior_job_version", "jeyuk_source_revision", "prior_source_revision"):
            value = fields[name]
            if value is not None:
                if isinstance(value, bool) or not isinstance(value, (int, Decimal)) or \
                        (isinstance(value, Decimal) and not value.is_finite()) or \
                        value < 1 or value != int(value):
                    raise ValueError('invalid execution binding version')
                fields[name] = int(value)
        epoch = fields["chat_auth_epoch"]
        if epoch is not None:
            if type(epoch) not in (int, Decimal) or not 0 <= epoch < 2**63 or epoch != int(epoch):
                raise ValueError("invalid stored customer chat epoch")
            fields["chat_auth_epoch"] = int(epoch)
        fields["feature"] = Feature(fields["feature"])
        fields['combi_binding'] = parse_combi_binding(fields['combi_binding'])
        return Execution(**fields)

    def execution_snapshot(self, execution_id: str) -> ExecutionSnapshot | None:
        """Read execution, state and version from the same consistent item."""
        item = self._get("EXEC", execution_id)
        if not item or item.get("tonkatsu_binding") is not None:
            return None
        version = item.get('version')
        if isinstance(version, bool) or not isinstance(version, (int, Decimal)) or \
                not Decimal(version).is_finite() or not 1 <= version < 2**63 or version != int(version):
            raise ValueError('invalid execution version')
        state = item.get('state')
        suppressed = item.get('result_suppressed', False)
        if not isinstance(state, str) or type(suppressed) is not bool or (suppressed and state != "FAILED"):
            raise ValueError('invalid execution state')
        return ExecutionSnapshot(self._execution_from_item(item), state, int(version), suppressed)

    def execution_state(self, execution_id: str) -> str | None:
        item = self._get("EXEC", execution_id)
        return item["state"] if item else None

    def execution_result(self, execution_id: str) -> dict[str, Any] | None:
        if self._customer_chat_only:
            raise RegistryConflict("result reads are unavailable to the customer chat listener")
        item = self.table.get_item(
            Key={"pk": _key("EXEC", execution_id)["pk"], "sk": "RESULT"},
            ConsistentRead=True,
        ).get("Item")
        if item and item.get("expires", 0) <= int(datetime.now(timezone.utc).timestamp()):
            return None
        return item

    def execution_status_snapshot(self, execution_id: str, tenant_id: str):
        """Return a stable owner-bound status; fail closed on concurrent changes."""
        first = self.execution_snapshot(execution_id)
        if first is None or first.execution.tenant_id != tenant_id or first.execution.chat_auth_epoch is not None:
            return None
        result = self.execution_result(execution_id)
        second = self.execution_snapshot(execution_id)
        if second != first:
            raise RegistryConflict('execution changed during status lookup')
        terminal = first.state in {'SUCCEEDED', 'FAILED'}
        if ((terminal and result is None and not first.result_suppressed)
                or (result is not None and (first.result_suppressed or not terminal or result.get('state') != first.state))):
            raise RegistryConflict('execution result and state disagree')
        return first, result

    def tonkatsu_status_snapshot(self, execution_id, *, owner, epoch, job_id):
        """Keep fryer records out of generic reads and bind results to a stable META."""
        row = self._get("EXEC", execution_id)
        if (
            not row or row.get("tonkatsu_binding") is None or row.get("tenant_id") != owner
            or row.get("job_id") != job_id
        ):
            return None
        binding = parse_tonkatsu_binding(row["tonkatsu_binding"])
        if binding.auth_epoch != epoch:
            return None
        execution = self._execution_from_item(row, verified_fryer=True)
        if (
            execution.execution_id != execution_id or execution.tenant_id != owner
            or (execution.job_id, execution.job_version) != (binding.current.job_id, binding.current.job_version)
            or (execution.prior_job_id, execution.prior_job_version) != (binding.prior.job_id, binding.prior.job_version)
            or execution.feature != Feature.RECIPE_CORRECTION or execution.data_classification != "SYNTHETIC"
            or execution.estimated_cost_usd != 0 or execution.external_transfer_approved is not False
            or any(value is not None for value in (execution.combi_binding, execution.credential_id,
                execution.comparison_id, execution.jeyuk_source_revision, execution.prior_source_revision,
                execution.external_transfer_consent_id))
        ):
            raise RegistryConflict("stored fryer result scope unavailable")
        version = history_integer(row.get("version"), 1, 2**63 - 1)
        state = row.get("state")
        if state not in {"PENDING", "RESERVED", "SUCCEEDED", "FAILED"}:
            raise RegistryConflict("stored fryer state unavailable")
        result = self.execution_result(execution_id)
        if self._get("EXEC", execution_id) != row:
            raise RegistryConflict("fryer execution changed during read")
        terminal = state in {"SUCCEEDED", "FAILED"}
        if terminal != (result is not None) or (result is not None and (
            result.get("pk") != row.get("pk") or result.get("sk") != "RESULT" or result.get("state") != state
            or result.get("model_id") != execution.model_id or result.get("provider") != "ollama"
            or result.get("actual_cost_usd") != 0 or result.get("settlement_status") != "SETTLED"
        )):
            raise RegistryConflict("fryer result and execution disagree")
        return ExecutionSnapshot(execution, state, version), binding, result

    def model(self, model_id: str) -> Model | None:
        item = self._get("MODEL", model_id)
        if not item:
            return None
        fields = {name: item.get(name) for name in Model.__dataclass_fields__}
        if "review_schema" in item and fields["state"] == "ACTIVE":
            # A direct write must not make an artifact-reviewed model eligible through a mutable alias.
            fields["state"] = "DISPATCH_BLOCKED"
        fields["tier"] = Tier(fields["tier"])
        fields["approved_at"] = _time(fields["approved_at"])
        fields["activated_at"] = _time(fields["activated_at"])
        return Model(**fields)

    def credential(self, credential_id: str) -> Credential | None:
        item = self._get("CREDENTIAL", credential_id)
        if not item:
            return None
        fields = {name: item.get(name) for name in Credential.__dataclass_fields__}
        fields["expires_at"] = _time(fields["expires_at"])
        return Credential(**fields)

    def consent(self, consent_id: str) -> Consent | None:
        item = self._get("CONSENT", consent_id)
        if not item:
            return None
        fields = {name: item[name] for name in Consent.__dataclass_fields__}
        fields["consented_at"] = _time(fields["consented_at"])
        return Consent(**fields)

    def _limit_id(self, scope: str, identifier: str) -> str:
        return f"{self.period}#{scope}#{identifier}"

    def _limit(self, scope: str, identifier: str) -> dict[str, Any] | None:
        return self._get("LIMIT", self._limit_id(scope, identifier))

    def budget(self, tenant_id: str, provider: str) -> Budget | None:
        tenant = self._limit("TENANT", tenant_id)
        provider_limit = self._limit("PROVIDER", provider)
        project = self._limit("PROJECT", "GLOBAL")
        if not tenant or not provider_limit or not project:
            return None
        return Budget(tenant["remaining_usd"], provider_limit["remaining_usd"],
                      project["remaining_usd"], int(tenant["calls_remaining"]))

    def local_available(self, model_id: str) -> bool:
        return model_id in self.local_models

    def _av(self, values: dict[str, Any]) -> dict[str, Any]:
        return {name: self.serializer.serialize(value) for name, value in values.items()}

    def _condition(self, kind: str, identifier: str) -> dict[str, Any]:
        key = _key(kind, identifier)
        version = self._read_versions.get(key["pk"])
        if version is None:
            raise RegistryConflict("record was not read consistently before reservation")
        return {"ConditionCheck": {"TableName": self.table_name, "Key": self._av(key),
                "ConditionExpression": "#v = :v", "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": self._av({":v": version})}}

    def _active_tenant_guard(self, tenant_id: str, *, expected_epoch: int | None = None) -> dict:
        if not self.auth_table or not isinstance(tenant_id, str) or not tenant_id or len(tenant_id) > 128:
            raise RegistryConflict("tenant authentication state unavailable")
        condition = "(attribute_not_exists(suspended) OR suspended = :false) AND attribute_not_exists(deletion_lock_request)"
        values = {":false": False}
        names = {}
        if self.require_principal:
            condition = 'attribute_exists(pk) AND #epoch >= :zero AND #epoch < :max AND ' + condition
            values.update({':zero': 0, ':max': 2**63})
            names['#epoch'] = 'epoch'
        if expected_epoch is not None:
            if type(expected_epoch) is not int or not 0 <= expected_epoch < 2**63:
                raise RegistryConflict('invalid authenticated epoch')
            condition = 'attribute_exists(pk) AND #epoch = :expected_epoch AND ' + condition
            values[':expected_epoch'] = expected_epoch
            names['#epoch'] = 'epoch'
        check = {"TableName": self.auth_table,
                "Key": self._av({"pk": f"USER#{tenant_id}"}),
                "ReturnValuesOnConditionCheckFailure": "NONE",
                "ConditionExpression": condition, "ExpressionAttributeValues": self._av(values)}
        if names:
            check['ExpressionAttributeNames'] = names
        return {'ConditionCheck': check}

    def recover_customer_chat(self, tenant_id: str, auth_epoch: int) -> bool:
        """Release this authenticated customer's expired local reservation."""
        if not isinstance(tenant_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tenant_id):
            raise RegistryConflict("customer chat owner is invalid")
        if not _valid_epoch(auth_epoch):
            raise RegistryConflict("customer chat epoch is invalid")
        auth_guard = self._active_tenant_guard(tenant_id, expected_epoch=auth_epoch)
        return self._recover_customer_chat(tenant_id, auth_epoch, [auth_guard])

    def reconcile_withdrawn_customer_chat(self, execution_id: str, *, subject: str, request_id: str,
                                          deletion_registry_table: str, expected_locked_epoch: int) -> bool:
        """Close one reviewed expired chat under the matching withdrawal lock."""
        if (not isinstance(subject, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", subject)
                or not _canonical_uuid(execution_id) or not _canonical_uuid(request_id)
                or not _valid_epoch(expected_locked_epoch)
                or not self.auth_table or not isinstance(deletion_registry_table, str) or not deletion_registry_table
                or deletion_registry_table in {self.auth_table, self.table_name}):
            raise ValueError("explicit chat withdrawal reconciliation scope required")
        lock = {"ConditionCheck": {"TableName": self.auth_table, "Key": self._av({"pk": f"USER#{subject}"}),
            "ConditionExpression": ("suspended = :yes AND deletion_lock_request = :request AND #epoch = :epoch "
                                    "AND withdrawal_request_id = :request AND #withdrawal_status = :deleting"),
            "ExpressionAttributeNames": {"#epoch": "epoch", "#withdrawal_status": "withdrawal_status"},
            "ExpressionAttributeValues": self._av({":yes": True, ":request": request_id,
                                                    ":epoch": expected_locked_epoch, ":deleting": "DELETING"}),
            "ReturnValuesOnConditionCheckFailure": "NONE"}}
        request = self._withdrawal_request_guard(deletion_registry_table, request_id)
        return self._recover_customer_chat(subject, expected_locked_epoch, [lock, request], exact_execution=execution_id)

    def _recover_customer_chat(self, tenant_id: str, current_epoch: int, guards: list[dict], *,
                               exact_execution: str | None = None) -> bool:
        pointer_key = _chat_marker(tenant_id)
        pointer = self._chat_get_item(pointer_key, "ACTIVE")
        if pointer is None:
            # The paired markers are introduced together. Exact recovery
            # cannot prove ownership or expiration for a pre-pair reservation.
            return exact_execution is None
        execution_id = pointer.get("chat_execution_id")
        if exact_execution is not None and execution_id != exact_execution:
            return False
        old_epoch = pointer.get("chat_auth_epoch")
        recover_after = pointer.get("chat_recover_after")
        if ((pointer.get("pk"), pointer.get("sk")) != (pointer_key["pk"], pointer_key["sk"])
                or not _canonical_uuid(execution_id)
                or type(old_epoch) not in (int, Decimal) or not 0 <= old_epoch <= current_epoch or old_epoch != int(old_epoch)
                or type(recover_after) not in (int, Decimal) or not 0 < recover_after < 2**63
                or recover_after != int(recover_after)):
            raise RegistryConflict("customer chat marker is invalid")
        now = int(datetime.now(timezone.utc).timestamp())
        if recover_after > now:
            return False
        execution_key = _key(CHAT_EXECUTION_KIND, execution_id)
        if self._customer_chat_only:
            row = self._chat_get_item(execution_key, "EXEC")
        else:
            row = self.table.get_item(Key=execution_key, ConsistentRead=True,
                ProjectionExpression=("pk, sk, #s, #v, reserved_provider, tenant_id, chat_auth_epoch, feature, "
                                      "model_id, estimated_cost_usd, credential_id, external_dispatch_protocol"),
                ExpressionAttributeNames={"#s": "state", "#v": "version"}).get("Item")
        if (not row or (row.get("pk"), row.get("sk")) != (execution_key["pk"], execution_key["sk"])
                or row.get("state") != "RESERVED" or row.get("reserved_provider") != "ollama"
                or row.get("tenant_id") != tenant_id
                or type(row.get("chat_auth_epoch")) not in (int, Decimal) or row["chat_auth_epoch"] != old_epoch
                or row.get("feature") != Feature.GENERAL_GUIDE.value or row.get("model_id") != "llama3.1:8b"
                or row.get("estimated_cost_usd") != 0 or row.get("credential_id") is not None
                or "external_dispatch_protocol" in row):
            raise RegistryConflict("customer chat reservation does not match its marker")
        try:
            version = history_integer(row.get("version"), 1, 2**63 - 2)
        except ValueError as error:
            raise RegistryConflict("customer chat reservation version is invalid") from error
        update = {"Update": {"TableName": self.table_name, "Key": self._av(execution_key),
            "UpdateExpression": ("SET #s = :final, #v = #v + :one, actual_cost_usd = :actual, "
                                 "settlement_status = :settlement, result_suppressed = :suppressed"),
            "ConditionExpression": ("#s = :reserved AND #v = :v AND tenant_id = :tenant "
                                    "AND chat_auth_epoch = :chat_epoch AND reserved_provider = :provider "
                                    "AND feature = :feature AND model_id = :model AND estimated_cost_usd = :actual "
                                    "AND (attribute_not_exists(credential_id) OR attribute_type(credential_id, :null_type)) "
                                    "AND attribute_not_exists(external_dispatch_protocol)"),
            "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
            "ExpressionAttributeValues": self._av({":reserved": "RESERVED", ":final": "FAILED", ":one": 1,
                ":v": version, ":tenant": tenant_id,
                ":chat_epoch": old_epoch, ":provider": "ollama", ":actual": Decimal("0"),
                ":feature": Feature.GENERAL_GUIDE.value, ":model": "llama3.1:8b", ":null_type": "NULL",
                ":settlement": "SETTLED", ":suppressed": True}),
            "ReturnValuesOnConditionCheckFailure": "NONE"}}
        deletes = self._chat_reservation_deletes(tenant_id, execution_id, old_epoch)
        marker = deletes[1]["Delete"]
        marker["ConditionExpression"] += " AND chat_recover_after = :deadline AND chat_recover_after <= :now"
        marker["ExpressionAttributeValues"].update(self._av({":deadline": recover_after, ":now": now}))
        actions = [update, *deletes, *guards]
        try:
            self.client.transact_write_items(TransactItems=actions,
                ClientRequestToken=_transaction_token(self.table_name, "recover-chat", execution_id, actions))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("customer chat reservation changed during recovery") from error
        return True

    def _chat_reservation_deletes(self, tenant_id: str, execution_id: str, epoch: int) -> list[dict]:
        return [
            {"Delete": {"TableName": self.table_name,
                        "Key": self._av({"pk": chat_active_partition(tenant_id),
                                         "sk": f"{CHAT_EXECUTION_PREFIX}{execution_id}"}),
                        "ConditionExpression": "attribute_exists(pk)",
                        "ReturnValuesOnConditionCheckFailure": "NONE"}},
            {"Delete": {"TableName": self.table_name, "Key": self._av(_chat_marker(tenant_id)),
                        "ConditionExpression": "chat_execution_id = :execution AND chat_auth_epoch = :chat_epoch",
                        "ExpressionAttributeValues": self._av({":execution": execution_id, ":chat_epoch": epoch}),
                        "ReturnValuesOnConditionCheckFailure": "NONE"}},
        ]

    def _withdrawal_request_guard(self, table_name: str, request_id: str) -> dict:
        return {"ConditionCheck": {"TableName": table_name,
            "Key": self._av({"pk": "REGISTRY", "sk": f"REQ#{request_id}"}),
            "ConditionExpression": "#status = :deleting AND request_id = :request AND attribute_not_exists(reconciliation_hold_until)",
            "ExpressionAttributeNames": {"#status": "status"},
            "ExpressionAttributeValues": self._av({":deleting": "DELETING", ":request": request_id}),
            "ReturnValuesOnConditionCheckFailure": "NONE"}}

    def active_execution_keys(self, tenant_id: str, limit: int = 100, cursor: str | None = None) -> dict:
        if not isinstance(tenant_id, str) or not tenant_id or len(tenant_id) > 128 or \
                type(limit) is not int or not 1 <= limit <= 100 or \
                (cursor is not None and (not isinstance(cursor, str) or not cursor.startswith("EXEC#") or len(cursor) > 261)):
            raise ValueError("invalid active execution inventory")
        pk = f"ACTIVE#{tenant_id}"
        args = {"KeyConditionExpression": Key("pk").eq(pk) & Key("sk").begins_with("EXEC#"),
                "ProjectionExpression": "pk, sk", "ConsistentRead": True, "Limit": limit}
        if cursor is not None:
            args["ExclusiveStartKey"] = {"pk": pk, "sk": cursor}
        page = self.table.query(**args)
        keys = []
        for item in page.get("Items", []):
            if item.get("pk") != pk or not isinstance(item.get("sk"), str) or not item["sk"].startswith("EXEC#"):
                raise ValueError("invalid active execution record")
            keys.append(item["sk"])
        next_key = page.get("LastEvaluatedKey")
        if next_key is not None and (not isinstance(next_key, dict) or set(next_key) != {"pk", "sk"} or
                next_key["pk"] != pk or not isinstance(next_key["sk"], str) or not next_key["sk"].startswith("EXEC#")):
            raise ValueError("invalid active execution checkpoint")
        return {"keys": keys, "next_cursor": next_key["sk"] if next_key else None}

    def _check_stored_combi(self, execution, *, version, state):
        # Determine Combi from storage too: omitting the caller binding must not
        # turn a protected execution into an ordinary reservation.
        item = self._get('EXEC', execution.execution_id)
        if item and item.get("tonkatsu_binding") is not None:
            raise RegistryConflict("fryer execution requires its dedicated guarded path")
        if execution.combi_binding is not None or (item and item.get('combi_binding') is not None):
            try:
                matches = item is not None and item['state'] == state and item['version'] == version and \
                    self._execution_from_item(item) == execution
            except (KeyError, ValueError, TypeError):
                matches = False
            if not matches:
                raise RegistryConflict('stored combi execution changed')

    def _verified_tonkatsu_item(self, execution_id, guard, completed_calls, *, expected_version=None):
        if type(guard) is not ReceivedTonkatsuReads:
            raise RegistryConflict("protected fryer reads required")
        item = self._get("EXEC", execution_id)
        if (not item or not guard.matches_stored(item, completed_calls=completed_calls)
            or (expected_version is not None and item["version"] != expected_version)):
            raise RegistryConflict("stored fryer execution changed")
        return item

    def tonkatsu_execution(self, execution_id, guard, *, completed_calls):
        item = self._verified_tonkatsu_item(execution_id, guard, completed_calls)
        return self._execution_from_item(item, verified_fryer=True)

    def verify_tonkatsu_execution(self, execution, guard, *, completed_calls):
        if self.tonkatsu_execution(execution.execution_id, guard, completed_calls=completed_calls) != execution:
            return False
        checks = guard.verification_checks(execution_id=execution.execution_id, completed_calls=completed_calls)
        if (checks[0]["ConditionCheck"]["TableName"] != self.auth_table
            or checks[-1]["ConditionCheck"]["TableName"] != self.table_name):
            return False
        try:
            self.client.transact_write_items(TransactItems=checks, ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException:
            return False
        return True

    def _fryer_transaction(self, execution, guard, update, completed_calls, *, failure=False):
        try:
            guarded_update, checks = guard.guard_transaction(update, execution_id=execution.execution_id,
                completed_calls=completed_calls, failure=failure)
            if not failure and (checks[0]["ConditionCheck"]["TableName"] != self.auth_table or any(
                check["ConditionCheck"]["TableName"] == self.table_name for check in checks
            )):
                raise ValueError("fryer transaction tables mismatch")
            return guarded_update, checks
        except (ValueError, TypeError, AttributeError, KeyError, IndexError) as error:
            raise RegistryConflict("fryer authorization changed") from error

    def _require_fryer_reservation(self, execution, provider, guard, version, completed_calls):
        if (provider != "ollama" or execution.estimated_cost_usd != 0
            or _key("MODEL", execution.model_id)["pk"] not in self._read_versions
            or (execution.downgrade_consent_id is not None
                and _key("CONSENT", execution.downgrade_consent_id)["pk"] not in self._read_versions)
        ):
            raise RegistryConflict("fryer execution requires a read local model and zero estimated cost")
        row = self._verified_tonkatsu_item(execution.execution_id, guard, completed_calls, expected_version=version)
        if self._execution_from_item(row, verified_fryer=True) != execution:
            raise RegistryConflict("stored fryer execution changed")

    def _combi_checks(self, execution, guard, *, version, completed_calls):
        if type(guard) is not ReceivedCombiReads or execution.combi_binding is None:
            raise RegistryConflict('protected combi reads required')
        try:
            if not guard.matches_transition(execution, version=version, completed_calls=completed_calls):
                raise ValueError('combi execution transition changed')
            checks = guard.settlement_checks(self._active_tenant_guard(
                execution.tenant_id, expected_epoch=execution.combi_binding.auth_epoch))
        except (ValueError, TypeError, AttributeError) as error:
            raise RegistryConflict('combi source authorization changed') from error
        if any(check['ConditionCheck']['TableName'] == self.table_name for check in checks):
            raise ValueError('combi source tables must differ from execution registry')
        return checks

    def reserve(self, execution: Execution, provider: str, *,
                combi_source_guard: ReceivedCombiReads | None = None,
                tonkatsu_source_guard: ReceivedTonkatsuReads | None = None,
                track_external_dispatch: bool = False, expected_epoch: int | None = None,
                chat_auth_epoch: int | None = None) -> None:
        """Claim one execution and all three limits in one DynamoDB transaction."""
        if (self._customer_chat_only != (chat_auth_epoch is not None) or execution.chat_auth_epoch != chat_auth_epoch
                or (chat_auth_epoch is not None and provider != "ollama")):
            raise RegistryConflict("execution is not bound to this customer chat")
        if chat_auth_epoch is not None:
            expected_epoch = chat_auth_epoch
        cost = execution.estimated_cost_usd
        key = self._execution_key(execution.execution_id)
        version = self._read_versions.get(key["pk"])
        if version is None:
            raise RegistryConflict("execution was not read consistently")
        if tonkatsu_source_guard is not None:
            self._require_fryer_reservation(execution, provider, tonkatsu_source_guard, version, 0)
        else:
            self._check_stored_combi(execution, version=version, state='PENDING')
        if execution.combi_binding is not None:
            if provider != 'ollama' or execution.estimated_cost_usd != 0:
                raise RegistryConflict('combi execution requires local zero-cost provider')
            combi_checks = self._combi_checks(execution, combi_source_guard, version=version, completed_calls=0)
        elif combi_source_guard is not None:
            raise ValueError('unexpected combi source guard')
        items = [self._active_tenant_guard(execution.tenant_id, expected_epoch=(
                    execution.combi_binding.auth_epoch if execution.combi_binding else expected_epoch)),
                 {"Update": {"TableName": self.table_name, "Key": self._av(key),
                  "UpdateExpression": "SET #s = :reserved, #v = #v + :one, reserved_provider = :provider",
                  "ConditionExpression": "#s = :pending AND #v = :v AND tenant_id = :tenant",
                  "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
                  "ExpressionAttributeValues": self._av({":reserved": "RESERVED", ":pending": "PENDING",
                                                         ":one": 1, ":v": version,
                                                         ":tenant": execution.tenant_id,
                                                         ":provider": provider})}}]
        update = items[1]["Update"]
        if chat_auth_epoch is not None:
            update["ConditionExpression"] += " AND chat_auth_epoch = :chat_epoch"
            update["ExpressionAttributeValues"][":chat_epoch"] = self.serializer.serialize(chat_auth_epoch)
        else:
            update["ConditionExpression"] += (
                " AND (attribute_not_exists(chat_auth_epoch) OR attribute_type(chat_auth_epoch, :null_type))")
            update["ExpressionAttributeValues"][":null_type"] = self.serializer.serialize("NULL")
        if track_external_dispatch:
            if (execution.feature == Feature.RECIPE_CORRECTION or not execution.credential_id
                    or not execution.external_transfer_consent_id or not provider or provider == "ollama"):
                raise ValueError("only unstructured external reservations support dispatch tracking")
            update = items[1]["Update"]
            update["UpdateExpression"] += ", external_dispatch_protocol = :protocol, external_dispatch_period = :period"
            update["ExpressionAttributeValues"].update(self._av({":protocol": "MARKER_V1", ":period": self.period}))
        for scope, identifier in (("TENANT", execution.tenant_id),
                                  ("PROVIDER", provider), ("PROJECT", "GLOBAL")):
            limit_id = self._limit_id(scope, identifier)
            limit_key = _key("LIMIT", limit_id)
            limit_version = self._read_versions.get(limit_key["pk"])
            if limit_version is None:
                raise RegistryConflict("limits were not read consistently")
            condition = "#v = :v AND remaining_usd >= :cost"
            if chat_auth_epoch is not None and scope != "TENANT":
                items.append({"ConditionCheck": {"TableName": self.table_name, "Key": self._av(limit_key),
                    "ConditionExpression": condition, "ExpressionAttributeNames": {"#v": "version"},
                    "ExpressionAttributeValues": self._av({":v": limit_version, ":cost": Decimal("0")}),
                    "ReturnValuesOnConditionCheckFailure": "NONE"}})
                continue
            update = "SET remaining_usd = remaining_usd - :cost, #v = #v + :one"
            if chat_auth_epoch is not None:
                update = "SET #v = #v + :one"
            values: dict[str, Any] = {":v": limit_version, ":cost": cost, ":one": 1}
            if scope == "TENANT":
                condition += " AND calls_remaining >= :one"
                update += ", calls_remaining = calls_remaining - :one"
            items.append({"Update": {"TableName": self.table_name, "Key": self._av(limit_key),
                         "UpdateExpression": update, "ConditionExpression": condition,
                         "ExpressionAttributeNames": {"#v": "version"},
                         "ExpressionAttributeValues": self._av(values)}})
        marker = ({"pk": chat_active_partition(execution.tenant_id),
                   "sk": f"{CHAT_EXECUTION_PREFIX}{execution.execution_id}"} if chat_auth_epoch is not None else
                  {"pk": f"ACTIVE#{execution.tenant_id}", "sk": f"EXEC#{execution.execution_id}"})
        if self._claim_worker:
            items.append(self._create_worker_record(marker, {"reservation_marker": True}))
        else:
            items.append({"Put": {"TableName": self.table_name, "Item": self._av(marker),
                                  "ConditionExpression": "attribute_not_exists(pk)"}})
        if chat_auth_epoch is not None:
            items.append({"Put": {"TableName": self.table_name,
                "Item": self._av({**_chat_marker(execution.tenant_id), "chat_execution_id": execution.execution_id,
                    "chat_auth_epoch": chat_auth_epoch,
                    "chat_recover_after": int(datetime.now(timezone.utc).timestamp()) + CHAT_RECOVERY_SECONDS}),
                "ConditionExpression": "attribute_not_exists(pk)",
                "ReturnValuesOnConditionCheckFailure": "NONE"}})
        checked: set[str] = set()
        for kind, identifier in (("MODEL", execution.model_id),
                                 ("CREDENTIAL", execution.credential_id),
                                 ("CONSENT", execution.external_transfer_consent_id),
                                 ("CONSENT", execution.downgrade_consent_id)):
            key = _key(kind, identifier)["pk"] if identifier else ""
            if key in self._read_versions and key not in checked:
                items.append(self._condition(kind, identifier))
                checked.add(key)
        if execution.combi_binding is not None:
            items[0:1] = combi_checks
        elif tonkatsu_source_guard is not None:
            update, checks = self._fryer_transaction(execution, tonkatsu_source_guard, items[1], 0)
            items[:2] = [*checks, update]
        try:
            # A retry after a known conditional failure has fresh versions and
            # therefore different transaction parameters. Preserve the token
            # only for byte-identical parameters (e.g. an uncertain response).
            token = _transaction_token(self.table_name, "reserve", execution.execution_id, items)
            self.client.transact_write_items(TransactItems=items, ClientRequestToken=token)
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("execution or authorization record changed, or limit exhausted") from error

    def authorize_external_dispatch(self, execution: Execution, provider: str, *,
                                    expected_epoch: int | None = None) -> None:
        """Claim one outbound call against the still-current reservation and grants."""
        if (execution.feature == Feature.RECIPE_CORRECTION or not execution.credential_id
                or not execution.external_transfer_consent_id or not provider or provider == "ollama"):
            raise ValueError("external execution authorization required")
        item = self._get("EXEC", execution.execution_id)
        key = _key("EXEC", execution.execution_id)
        if (not item or item.get("state") != "RESERVED" or item.get("reserved_provider") != provider
                or item.get("external_dispatch_protocol") != "MARKER_V1" or item.get("external_dispatch_period") != self.period
                or self._execution_from_item(item) != execution):
            raise RegistryConflict("reservation changed before external dispatch")
        actions = [self._active_tenant_guard(execution.tenant_id, expected_epoch=expected_epoch), {
            "Update": {"TableName": self.table_name, "Key": self._av(key),
                "ConditionExpression": "#s = :reserved AND #v = :v AND tenant_id = :tenant AND reserved_provider = :provider "
                                       "AND external_dispatch_protocol = :protocol AND external_dispatch_period = :period "
                                       "AND attribute_not_exists(external_dispatch_authorized)",
                "UpdateExpression": "SET external_dispatch_authorized = :yes, #v = #v + :one",
                "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
                "ExpressionAttributeValues": self._av({":reserved": "RESERVED", ":v": self._read_versions[key["pk"]],
                    ":tenant": execution.tenant_id, ":provider": provider, ":protocol": "MARKER_V1", ":period": self.period,
                    ":yes": True, ":one": 1}),
                "ReturnValuesOnConditionCheckFailure": "NONE"},
            },
            self._condition("MODEL", execution.model_id), self._condition("CREDENTIAL", execution.credential_id),
            self._condition("CONSENT", execution.external_transfer_consent_id)]
        if execution.downgrade_consent_id is not None and execution.downgrade_consent_id != execution.external_transfer_consent_id:
            actions.append(self._condition("CONSENT", execution.downgrade_consent_id))
        actions.append({"Update": {"TableName": self.table_name,
            "Key": self._av({"pk": f"ACTIVE#{execution.tenant_id}", "sk": f"EXEC#{execution.execution_id}"}),
            "UpdateExpression": "SET external_dispatch_authorized = :yes",
            "ConditionExpression": "attribute_exists(pk) AND attribute_not_exists(external_dispatch_authorized)",
            "ExpressionAttributeValues": self._av({":yes": True}),
            "ReturnValuesOnConditionCheckFailure": "NONE"}})
        try:
            # The SDK may retry one invocation, but a later caller must fail the
            # marker condition even when its requested call is otherwise identical.
            self.client.transact_write_items(TransactItems=actions, ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            reasons = getattr(error, "response", {}).get("CancellationReasons") or []
            if (len(reasons) == len(actions) and reasons[-1].get("Code") == "None"
                    and sum(reason.get("Code") == "ConditionalCheckFailed" for reason in reasons[:-1]) == 1
                    and all(reason.get("Code") in {"None", "ConditionalCheckFailed"} for reason in reasons[:-1])):
                raise ExternalDispatchRejected("external dispatch was rejected before claiming a call") from error
            raise RegistryConflict("external dispatch authorization changed") from error

    def reconcile_unstarted_external(self, execution_id: str, *, subject: str, request_id: str,
                                     deletion_registry_table: str) -> None:
        """Refund a locked reservation only when the tracked call was never authorized."""
        try:
            if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", subject) or str(UUID(request_id)) != request_id
                    or not isinstance(deletion_registry_table, str) or not deletion_registry_table
                    or deletion_registry_table in {self.auth_table, self.table_name}):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError("explicit withdrawal reconciliation scope required") from None
        execution = self.execution(execution_id)
        if execution is None or execution.tenant_id != subject:
            raise RegistryConflict("withdrawal reservation unavailable")
        self.finish(execution_id, succeeded=False, actual_cost_usd=Decimal("0"),
                     error_code="EXTERNAL_DISPATCH_REJECTED", expected_execution=execution,
                     require_unclaimed_dispatch=True, _withdrawal_lock=(deletion_registry_table, request_id))

    def reserve_local_retry(self, execution: Execution, attempt: int, *,
                            combi_source_guard: ReceivedCombiReads | None = None,
                            tonkatsu_source_guard: ReceivedTonkatsuReads | None = None) -> None:
        """Atomically record a local recipe retry and consume one additional call.

        Authorization, model, consent and budget must have been read through a
        fresh policy check. An uncertain transaction result must not be treated
        as permission to invoke the model.
        """
        if type(attempt) is not int or attempt not in (2, 3) or \
                execution.feature != Feature.RECIPE_CORRECTION or execution.estimated_cost_usd != 0:
            raise ValueError("only local zero-cost recipe retries are supported")
        execution_key = _key("EXEC", execution.execution_id)
        tenant_key = _key("LIMIT", self._limit_id("TENANT", execution.tenant_id))
        execution_version = self._read_versions.get(execution_key["pk"])
        tenant_version = self._read_versions.get(tenant_key["pk"])
        if execution_version is None or tenant_version is None:
            raise RegistryConflict("execution or tenant limit was not read consistently")
        if tonkatsu_source_guard is not None:
            self._require_fryer_reservation(execution, "ollama", tonkatsu_source_guard, execution_version, attempt - 1)
        else:
            self._check_stored_combi(execution, version=execution_version, state='RESERVED')
        if execution.combi_binding is not None:
            combi_checks = self._combi_checks(execution, combi_source_guard,
                version=execution_version, completed_calls=attempt - 1)
        elif combi_source_guard is not None:
            raise ValueError('unexpected combi source guard')
        values = {":v": execution_version, ":reserved": "RESERVED", ":tenant": execution.tenant_id,
                  ":provider": "ollama", ":feature": Feature.RECIPE_CORRECTION.value,
                  ":retry": attempt - 1, ":one": 1}
        retry_condition = "attribute_not_exists(retry_count)" if attempt == 2 else "retry_count = :previous"
        if attempt == 3:
            values[":previous"] = 1
        expires = int((datetime.now(timezone.utc) + timedelta(days=90)).timestamp())
        items = [
            self._active_tenant_guard(execution.tenant_id),
            {"Update": {"TableName": self.table_name, "Key": self._av(execution_key),
                "UpdateExpression": "SET #v = #v + :one, retry_count = :retry",
                "ConditionExpression": "#v = :v AND #s = :reserved AND tenant_id = :tenant AND "
                    "reserved_provider = :provider AND feature = :feature AND " + retry_condition,
                "ExpressionAttributeNames": {"#v": "version", "#s": "state"},
                "ExpressionAttributeValues": self._av(values)}},
            {"Update": {"TableName": self.table_name, "Key": self._av(tenant_key),
                "UpdateExpression": "SET #v = #v + :one, calls_remaining = calls_remaining - :one",
                "ConditionExpression": "#v = :v AND calls_remaining >= :one",
                "ExpressionAttributeNames": {"#v": "version"},
                "ExpressionAttributeValues": self._av({":v": tenant_version, ":one": 1})}},
            {"Put": {"TableName": self.table_name,
                "Item": self._av({"pk": execution_key["pk"], "sk": f"CALL#{attempt}",
                                  "attempt": attempt, "state": "RESERVED", "provider": "ollama",
                                  "model_id": execution.model_id, "expires": expires}),
                "ConditionExpression": "attribute_not_exists(pk)"}},
        ]
        for kind, identifier in (("MODEL", execution.model_id),
                                 ("CONSENT", execution.downgrade_consent_id),
                                 ("LIMIT", self._limit_id("PROVIDER", "ollama")),
                                 ("LIMIT", self._limit_id("PROJECT", "GLOBAL"))):
            if identifier:
                items.append(self._condition(kind, identifier))
        if execution.combi_binding is not None:
            items[0:1] = combi_checks
        elif tonkatsu_source_guard is not None:
            update, checks = self._fryer_transaction(execution, tonkatsu_source_guard, items[1], attempt - 1)
            items[:2] = [*checks, update]
        try:
            self.client.transact_write_items(TransactItems=items, ClientRequestToken=str(uuid4()))
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("retry conflict or call limit exhausted") from error

    def finish(self, execution_id: str, *, succeeded: bool, actual_cost_usd: Decimal,
               response_text: str | None = None, error_code: str | None = None,
               expected_execution: Execution | None = None,
               recipe_source_guard: BoundRecipeSourceGuard | None = None,
               combi_source_guard: ReceivedCombiReads | None = None,
               tonkatsu_source_guard: ReceivedTonkatsuReads | None = None,
               require_unclaimed_dispatch: bool = False,
               chat_auth_epoch: int | None = None,
               _withdrawal_lock: tuple[str, str] | None = None) -> bool:
        """Settle atomically. Return False when a blocked account's result was suppressed."""
        if self._customer_chat_only != (chat_auth_epoch is not None):
            raise RegistryConflict("execution belongs to another registry scope")
        if succeeded != (response_text is not None) or (not succeeded and not error_code):
            raise ValueError("success requires a response; failure requires an error code")
        if response_text is not None and len(response_text.encode("utf-8")) > 16384:
            raise ValueError("model response exceeds the first-flow limit")
        if recipe_source_guard is not None and (not succeeded or expected_execution is None or
                type(recipe_source_guard) is not BoundRecipeSourceGuard or
                recipe_source_guard.execution != expected_execution or expected_execution.execution_id != execution_id):
            raise ValueError('invalid recipe settlement guard')
        if recipe_source_guard is not None and recipe_source_guard.read_authorization is not None and \
                (type(recipe_source_guard.read_authorization) is not DynamoRecipeReadAuthorization or
                 recipe_source_guard.read_authorization.observation.auth_table != self.auth_table):
            raise ValueError('recipe authorization table must match execution authentication')
        if recipe_source_guard is not None and recipe_source_guard.read_authorization is not None and (
                type(recipe_source_guard.guard) is not DynamoRecipeSourceGuard or
                type(recipe_source_guard.history_authorization) is not DynamoPriorHistoryConditions or
                recipe_source_guard.history_authorization.cooking_table != recipe_source_guard.guard.cooking.name or
                not recipe_source_guard.history_authorization.matches(expected_execution, recipe_source_guard.read_authorization)):
            raise ValueError('registered recipe settlement requires protected history conditions')
        item = self._get("EXEC", execution_id)
        if not item or item["state"] != "RESERVED" or actual_cost_usd < 0:
            raise RegistryConflict("execution is not reserved or actual cost is invalid")
        if item.get("external_dispatch_period", self.period) != self.period:
            raise RegistryConflict("reservation belongs to a different accounting period")
        fryer = tonkatsu_source_guard is not None
        if fryer:
            retry_count = item.get("retry_count", 0)
            if (type(tonkatsu_source_guard) is not ReceivedTonkatsuReads or expected_execution is None
                or combi_source_guard is not None or recipe_source_guard is not None or actual_cost_usd != 0
                or type(retry_count) not in (int, Decimal) or retry_count not in (0, 1, 2)
                or not tonkatsu_source_guard.matches_stored(item, completed_calls=1 + int(retry_count))
            ):
                raise RegistryConflict("invalid fryer settlement progression")
        if expected_execution is not None:
            try:
                matches = self._execution_from_item(item, verified_fryer=fryer) == expected_execution
            except (KeyError, TypeError, ValueError):
                matches = False
            if not matches:
                raise RegistryConflict("execution changed before settlement")
        stored_execution = self._execution_from_item(item, verified_fryer=fryer)
        if stored_execution.chat_auth_epoch != chat_auth_epoch:
            raise RegistryConflict("execution is not bound to this customer chat")
        if require_unclaimed_dispatch and (succeeded or actual_cost_usd != 0 or expected_execution is None
                or stored_execution.feature == Feature.RECIPE_CORRECTION or not stored_execution.credential_id
                or not stored_execution.external_transfer_consent_id or item.get("external_dispatch_protocol") != "MARKER_V1"):
            raise ValueError("unclaimed dispatch settlement requires a known unstructured external reservation")
        if _withdrawal_lock is not None and not require_unclaimed_dispatch:
            raise ValueError("withdrawal settlement requires dispatch tracking")
        combi_checks = []
        if stored_execution.combi_binding is not None and succeeded:
            retry_count = item.get('retry_count', 0)
            if type(retry_count) not in (int, Decimal) or retry_count not in (0, 1, 2) or \
                    item['reserved_provider'] != 'ollama' or recipe_source_guard is not None:
                raise RegistryConflict('invalid combi settlement progression')
            combi_checks = self._combi_checks(stored_execution, combi_source_guard,
                version=self._read_versions[_key('EXEC', execution_id)['pk']], completed_calls=1 + int(retry_count))
        elif combi_source_guard is not None:
            raise ValueError('unexpected combi settlement guard')
        provider = item["reserved_provider"]
        tenant_id = item["tenant_id"]
        if chat_auth_epoch is not None:
            if provider != "ollama" or actual_cost_usd != 0:
                raise RegistryConflict("customer local chat requires zero-cost Ollama settlement")
        elif self.budget(tenant_id, provider) is None:
            raise RegistryConflict("limit record is missing")
        delta = actual_cost_usd - item["estimated_cost_usd"]
        overage = max(delta, Decimal("0"))
        settlement_status = "REVIEW_REQUIRED" if overage else "SETTLED"
        execution_key = self._execution_key(execution_id)
        execution_update = {"Update": {"TableName": self.table_name, "Key": self._av(execution_key),
                    "UpdateExpression": "SET #s = :final, #v = #v + :one, actual_cost_usd = :actual, settlement_status = :settlement",
                    "ConditionExpression": "#s = :reserved AND #v = :v",
                    "ExpressionAttributeNames": {"#s": "state", "#v": "version"},
                    "ExpressionAttributeValues": self._av({":final": "SUCCEEDED" if succeeded else "FAILED",
                                                           ":reserved": "RESERVED", ":one": 1,
                                                           ":actual": actual_cost_usd,
                                                           ":settlement": settlement_status,
                                                           ":v": self._read_versions[execution_key["pk"]]})}}
        if chat_auth_epoch is not None:
            update = execution_update["Update"]
            update["ConditionExpression"] += " AND chat_auth_epoch = :chat_epoch"
            update["ExpressionAttributeValues"][":chat_epoch"] = self.serializer.serialize(chat_auth_epoch)
        changes = [execution_update]
        completed_at = datetime.now(timezone.utc)
        result = {"state": "SUCCEEDED" if succeeded else "FAILED",
                  "model_id": item["model_id"], "provider": provider,
                  "actual_cost_usd": actual_cost_usd,
                  "settlement_status": settlement_status,
                  "unreconciled_usd": overage,
                  "completed_at": completed_at.isoformat(),
                  "expires": int((completed_at + timedelta(days=90)).timestamp()),
                  "response_text": response_text, "error_code": error_code}
        changes.append(self.new_result_write(execution_id, result))
        accounting = []
        # Strict chat already consumed a call in reserve. There is no cost
        # delta to refund or collect, so settlement must not touch shared limits.
        if chat_auth_epoch is None:
            for scope, identifier in (("TENANT", tenant_id), ("PROVIDER", provider),
                                      ("PROJECT", "GLOBAL")):
                key = _key("LIMIT", self._limit_id(scope, identifier))
                version = self._read_versions[key["pk"]]
                condition = "#v = :v"
                values: dict[str, Any] = {":one": 1, ":v": version}
                if overage:
                    values[":zero"] = Decimal("0")
                    update = "SET remaining_usd = :zero, #v = #v + :one"
                    if scope == "TENANT":
                        update += ", calls_remaining = :zero"
                elif delta < 0:
                    values[":refund"] = -delta
                    update = "SET remaining_usd = remaining_usd + :refund, #v = #v + :one"
                else:
                    update = "SET #v = #v + :one"
                accounting.append({"Update": {"TableName": self.table_name, "Key": self._av(key),
                                "UpdateExpression": update,
                                "ConditionExpression": condition,
                                "ExpressionAttributeNames": {"#v": "version"},
                                "ExpressionAttributeValues": self._av(values)}})
        marker = {"TableName": self.table_name,
                  "Key": self._av({"pk": f"ACTIVE#{tenant_id}", "sk": f"EXEC#{execution_id}"})}
        if require_unclaimed_dispatch:
            execution_update["Update"]["ConditionExpression"] += " AND attribute_not_exists(external_dispatch_authorized)"
            marker.update(ConditionExpression="attribute_exists(pk) AND attribute_not_exists(external_dispatch_authorized)",
                          ReturnValuesOnConditionCheckFailure="NONE")
        if chat_auth_epoch is not None:
            accounting.extend(self._chat_reservation_deletes(tenant_id, execution_id, chat_auth_epoch))
        else:
            accounting.append({"Delete": marker})
        if _withdrawal_lock is not None:
            update = execution_update["Update"]
            update["ConditionExpression"] += " AND external_dispatch_protocol = :protocol AND external_dispatch_period = :period"
            update["ExpressionAttributeValues"].update(self._av({":protocol": "MARKER_V1", ":period": self.period}))
            for action in [execution_update, *accounting]:
                if "Update" in action:
                    action["Update"]["ReturnValuesOnConditionCheckFailure"] = "NONE"
            self._settle_blocked_call(execution_id, tenant_id, execution_update, accounting, overage,
                                      withdrawal_lock=_withdrawal_lock)
            return False
        changes.extend(accounting)
        changes.extend(combi_checks)
        if fryer:
            changes[0], checks = self._fryer_transaction(stored_execution, tonkatsu_source_guard, changes[0],
                                                         1 + int(retry_count), failure=not succeeded)
            changes.extend(checks)
        if recipe_source_guard is not None:
            try:
                checks = recipe_source_guard.settlement_checks()
            except ValueError as error:
                raise RegistryConflict('recipe source changed during settlement') from error
            if any(check['ConditionCheck']['TableName'] == self.table_name for check in checks):
                raise ValueError('recipe source tables must differ from execution registry')
            changes.extend(checks)
        unstructured = stored_execution.feature != Feature.RECIPE_CORRECTION
        if unstructured:
            changes.append(self._active_tenant_guard(tenant_id, expected_epoch=chat_auth_epoch))
        try:
            token = _transaction_token(self.table_name, "finish", execution_id, changes)
            self.client.transact_write_items(TransactItems=changes, ClientRequestToken=token)
        except self.client.exceptions.TransactionCanceledException as error:
            reasons = getattr(error, "response", {}).get("CancellationReasons") or []
            if (not unstructured or len(reasons) != len(changes) or reasons[-1].get("Code") != "ConditionalCheckFailed"
                    or any(reason.get("Code") != "None" for reason in reasons[:-1])):
                raise RegistryConflict("execution or limit changed during settlement") from error
            self._settle_blocked_call(execution_id, tenant_id, execution_update, accounting, overage,
                                      expected_epoch=chat_auth_epoch)
            return False
        return True

    def _settle_blocked_call(self, execution_id, tenant_id, execution_update, accounting, overage, *,
                             withdrawal_lock=None, expected_epoch=None):
        # Release the active marker and keep cost metadata without writing a RESULT row.
        # Recheck the blocked state in this transaction. A generic conflict or a
        # changed account cannot authorize closing the previously rejected result.
        update = execution_update["Update"]
        values = {**update["ExpressionAttributeValues"],
                  **self._av({":final": "FAILED", ":overage": overage, ":suppressed": True})}
        blocked = "suspended = :yes OR attribute_exists(deletion_lock_request)"
        if self.require_principal or expected_epoch is not None:
            blocked = "attribute_not_exists(pk) OR " + blocked
        blocked_values = {":yes": True}
        blocked_names = {}
        if expected_epoch is not None:
            blocked += " OR attribute_not_exists(#epoch) OR #epoch <> :expected_epoch"
            blocked_values[":expected_epoch"] = expected_epoch
            blocked_names["#epoch"] = "epoch"
        if withdrawal_lock is not None:
            registry, request_id = withdrawal_lock
            blocked = "suspended = :yes AND deletion_lock_request = :request"
            blocked_values[":request"] = request_id
        actions = [{"Update": {**update, "ExpressionAttributeValues": values,
            "UpdateExpression": update["UpdateExpression"] + ", unreconciled_usd = :overage, result_suppressed = :suppressed"}},
            *accounting,
            {"ConditionCheck": {"TableName": self.auth_table, "Key": self._av({"pk": f"USER#{tenant_id}"}),
                "ConditionExpression": blocked,
                "ExpressionAttributeValues": self._av(blocked_values),
                **({"ExpressionAttributeNames": blocked_names} if blocked_names else {}),
                "ReturnValuesOnConditionCheckFailure": "NONE"}}]
        if withdrawal_lock is not None:
            actions.append(self._withdrawal_request_guard(registry, request_id))
        token = _transaction_token(self.table_name, "finish-blocked", execution_id, actions)
        try:
            self.client.transact_write_items(TransactItems=actions, ClientRequestToken=token)
        except self.client.exceptions.TransactionCanceledException as error:
            raise RegistryConflict("execution or account changed during blocked settlement") from error
