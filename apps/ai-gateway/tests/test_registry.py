import unittest
import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

from boto3.dynamodb.types import TypeDeserializer
from botocore.session import get_session
from botocore.validate import validate_parameters

from foodtech_ai_gateway.policy import Caller, Consent, Credential, Execution, Feature, GatewayPolicy, Model, Tier, _active
from foodtech_ai_gateway.registry import DynamoRegistry, RegistryConflict, _transaction_token
from foodtech_ai_gateway.service import GatewayService
from foodtech_ai_gateway.ollama import OllamaResult
from foodtech_ai_gateway.recipe_source_guard import BoundRecipeSourceGuard
from foodtech_contracts.recommendation_guard import Evidence
from foodtech_contracts.recommendation_output import JeyukBaseline, TonkatsuBaseline


NOW = datetime.now(timezone.utc)


class ConditionalCheckFailedException(ValueError):
    pass


class TransactionCanceledException(Exception):
    @classmethod
    def failed_condition(cls, failed_index, size):
        error = cls()
        error.response = {"CancellationReasons": [
            {"Code": "ConditionalCheckFailed" if index == failed_index else "None"} for index in range(size)]}
        return error


class MemoryTable:
    def __init__(self):
        self.items = {}

    def get_item(self, *, Key, ConsistentRead, ProjectionExpression=None, ExpressionAttributeNames=None):
        assert ConsistentRead
        value = self.items.get((Key["pk"], Key["sk"]))
        if value and ProjectionExpression:
            names = ExpressionAttributeNames or {}
            fields = (names.get(field, field) for field in ProjectionExpression.split(", "))
            value = {field: value[field] for field in fields if field in value}
        return {"Item": dict(value)} if value else {}

    def put_item(self, *, Item, ConditionExpression):
        key = (Item["pk"], Item["sk"])
        if key in self.items:
            raise ConditionalCheckFailedException("duplicate record")
        self.items[key] = dict(Item)

    def update_item(self, **kwargs):
        item = self.items[(kwargs["Key"]["pk"], "META")]
        if item["state"] != "RESERVED":
            raise ValueError("invalid state transition")
        item["state"] = kwargs["ExpressionAttributeValues"][":final"]
        item["version"] += 1


class MemoryResource:
    def __init__(self):
        self.table = MemoryTable()

    def Table(self, name):
        return self.table


class AtomicClient:
    exceptions = SimpleNamespace(TransactionCanceledException=TransactionCanceledException,
                                 ConditionalCheckFailedException=ConditionalCheckFailedException)

    def __init__(self, table):
        self.table = table
        self.decoder = TypeDeserializer()
        self.before_commit = None
        self.calls = []
        self.auth_states = {f'USER#{name}': {} for name in
                            ('tenant-a', 'customer-1', 'customer-a', 'new-customer')}
        self.deletion_requests = {}

    def _decode(self, values):
        return {name: self.decoder.deserialize(value) for name, value in values.items()}

    def transact_write_items(self, *, TransactItems, ClientRequestToken=None):
        assert ClientRequestToken is None or len(ClientRequestToken) == 36
        if self.before_commit:
            self.before_commit()
            self.before_commit = None
        self.calls.append(TransactItems)
        updates = []
        puts = []
        deletes = []
        for index, action in enumerate(TransactItems):
            if "Delete" in action:
                spec = action["Delete"]
                key = self._decode(spec["Key"])
                condition = spec.get("ConditionExpression", "")
                item = self.table.items.get((key["pk"], key["sk"]))
                if "external_dispatch_authorized" in spec.get("ConditionExpression", ""):
                    if not item or "external_dispatch_authorized" in item:
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                if condition == "attribute_exists(pk)" and not item:
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                if "chat_execution_id = :execution" in condition:
                    values = self._decode(spec["ExpressionAttributeValues"])
                    if (not item or item.get("chat_execution_id") != values[":execution"]
                            or item.get("chat_auth_epoch") != values[":chat_epoch"]
                            or (":deadline" in values and (
                                item.get("chat_recover_after") != values[":deadline"]
                                or item["chat_recover_after"] > values[":now"]))):
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                deletes.append(key)
                continue
            if "Put" in action:
                spec = action["Put"]
                value = self._decode(spec["Item"])
                old = self.table.items.get((value["pk"], value["sk"]))
                if spec.get("ConditionExpression") == "attribute_not_exists(pk)":
                    if old:
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                else:
                    for condition in spec["ConditionExpression"].split(" AND "):
                        name, expected = condition.split(" = ")
                        name = spec["ExpressionAttributeNames"].get(name, name)
                        values = self._decode(spec["ExpressionAttributeValues"])
                        if not old or old.get(name) != values[expected]:
                            raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                puts.append(value)
                continue
            spec = action.get("Update") or action["ConditionCheck"]
            key = self._decode(spec["Key"])
            if spec.get("TableName") == "auth-test":
                state = self.auth_states.get(key["pk"], {})
                blocked = state.get("suspended") is True or "deletion_lock_request" in state
                if "suspended = :yes" in spec["ConditionExpression"]:
                    values = self._decode(spec["ExpressionAttributeValues"])
                    request = values.get(":request")
                    if request is not None and (state.get("suspended") is not True or
                                                state.get("deletion_lock_request") != request):
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                    if "#withdrawal_status = :deleting" in spec["ConditionExpression"] and (
                        state.get("withdrawal_request_id") != request or state.get("epoch") != values[":epoch"]
                        or state.get("withdrawal_status") != values[":deleting"]
                    ):
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                    missing_is_blocked = ("attribute_not_exists(pk)" in spec["ConditionExpression"]
                                          and key["pk"] not in self.auth_states)
                    expected = values.get(":expected_epoch")
                    epoch_mismatch = ("#epoch <> :expected_epoch" in spec["ConditionExpression"]
                                      and state.get("epoch") != expected)
                    if not blocked and not missing_is_blocked and not epoch_mismatch:
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                    continue
                if 'attribute_exists(pk)' in spec['ConditionExpression']:
                    epoch = state.get('epoch')
                    if key['pk'] not in self.auth_states or isinstance(epoch, bool) or \
                            not isinstance(epoch, (int, Decimal)) or not 0 <= epoch < 2**63:
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                if blocked:
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                expected = self._decode(spec['ExpressionAttributeValues']).get(':expected_epoch')
                if expected is not None and state.get('epoch') != expected:
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                continue
            if spec["TableName"] == "deletion-registry-test":
                request = self._decode(spec["ExpressionAttributeValues"])[":request"]
                entry = self.deletion_requests.get(key["sk"], {})
                if entry.get("status") != "DELETING" or entry.get("request_id") != request or "reconciliation_hold_until" in entry:
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                continue
            if spec.get("ConditionExpression") == "attribute_not_exists(pk)":
                if (key["pk"], key["sk"]) in self.table.items:
                    raise TransactionCanceledException()
                if "Update" in action:
                    values = self._decode(spec["ExpressionAttributeValues"])
                    assignments = spec["UpdateExpression"].removeprefix("SET ").split(", ")
                    fields = {}
                    for assignment in assignments:
                        name, placeholder = assignment.split(" = ")
                        fields[spec["ExpressionAttributeNames"][name]] = values[placeholder]
                    puts.append({**key, **fields})
                continue
            values = self._decode(spec["ExpressionAttributeValues"])
            item = self.table.items.get((key["pk"], key["sk"]))
            if "ConditionCheck" in action and "claim_reference = :reference" in spec["ConditionExpression"]:
                if (not item or (item.get("state"), item.get("tenant_id"), item.get("claim_reference"),
                                 item.get("claim_auth_epoch")) !=
                        (values[":pending"], values[":owner"], values[":reference"], values[":epoch"])):
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                continue
            if key["pk"].startswith("ACTIVE#") and "external_dispatch_authorized" in spec.get("UpdateExpression", ""):
                if not item or "external_dispatch_authorized" in item:
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                updates.append((key, values, spec["UpdateExpression"]))
                continue
            if not item or item["version"] != values[":v"]:
                raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if ("ConditionCheck" in action and "remaining_usd >= :cost" in spec["ConditionExpression"]
                    and item.get("remaining_usd", Decimal("-1")) < values[":cost"]):
                raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if "external_dispatch_protocol = :protocol" in spec["ConditionExpression"] and (
                item.get("external_dispatch_protocol"), item.get("external_dispatch_period")
            ) != (values[":protocol"], values[":period"]):
                raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if (("chat_auth_epoch = :chat_epoch" in spec["ConditionExpression"]
                    and item.get("chat_auth_epoch") != values[":chat_epoch"])
                    or ("attribute_not_exists(chat_auth_epoch)" in spec["ConditionExpression"]
                        and item.get("chat_auth_epoch") is not None)):
                raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if ("attribute_not_exists(external_dispatch_authorized)" in spec["ConditionExpression"]
                    and "external_dispatch_authorized" in item):
                raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if "ConditionCheck" in action and ":reserved" in values:
                if (item.get("state"), item.get("tenant_id"), item.get("reserved_provider")) != (
                        values[":reserved"], values[":tenant"], values[":provider"]):
                    raise TransactionCanceledException.failed_condition(index, len(TransactItems))
            if "Update" in action:
                if key["pk"].startswith(("EXEC#", "CHATEXEC#")):
                    if item["state"] != values.get(":pending", values.get(":reserved")) or (
                        ":tenant" in values and item["tenant_id"] != values[":tenant"]
                    ):
                        raise TransactionCanceledException()
                    if (":reserved" in values and ":provider" in values and ":yes" in values
                            and item.get("reserved_provider") != values[":provider"]):
                        raise TransactionCanceledException.failed_condition(index, len(TransactItems))
                    if ":retry" in values and (item.get("retry_count", 0) != values[":retry"] - 1 or
                            item.get("reserved_provider") != values[":provider"] or
                            item.get("feature") != values[":feature"]):
                        raise TransactionCanceledException()
                elif key["pk"].startswith("QUOTE#"):
                    if item["state"] != values[":open"] or item["tenant_id"] != values[":tenant"] or \
                            item["expires"] <= values[":now"]:
                        raise TransactionCanceledException()
                elif ":cost" in values:
                    if item["remaining_usd"] < values[":cost"] or (
                        "TENANT#" in key["pk"] and item["calls_remaining"] < 1
                    ):
                        raise TransactionCanceledException()
                elif "calls_remaining = calls_remaining - :one" in spec["UpdateExpression"] and item["calls_remaining"] < 1:
                    raise TransactionCanceledException()
                elif ":delta" in values and item["remaining_usd"] < values[":delta"]:
                    raise TransactionCanceledException()
                updates.append((key, values, spec["UpdateExpression"]))
        # Validate every condition before mutating any item.
        for key, values, expression in updates:
            item = self.table.items[(key["pk"], key["sk"])]
            if key["pk"].startswith("ACTIVE#"):
                item["external_dispatch_authorized"] = values[":yes"]
                continue
            item["version"] += 1
            if key["pk"].startswith(("EXEC#", "CHATEXEC#")):
                item["state"] = values.get(":final", "RESERVED")
                if ":retry" in values:
                    item["retry_count"] = values[":retry"]
                elif ":provider" in values and ":actual" not in values:
                    item["reserved_provider"] = values[":provider"]
                    if ":yes" in values:
                        item["external_dispatch_authorized"] = values[":yes"]
                    elif ":protocol" in values and item["state"] == "RESERVED":
                        item["external_dispatch_protocol"] = values[":protocol"]
                        item["external_dispatch_period"] = values[":period"]
                else:
                    item["actual_cost_usd"] = values[":actual"]
                    item["settlement_status"] = values[":settlement"]
                    if ":overage" in values:
                        item["unreconciled_usd"] = values[":overage"]
                    if ":suppressed" in values:
                        item["result_suppressed"] = values[":suppressed"]
            elif key["pk"].startswith("QUOTE#"):
                item["state"] = values[":used"]
            else:
                if ":cost" in values:
                    item["remaining_usd"] -= values[":cost"]
                elif ":zero" in values:
                    item["remaining_usd"] = values[":zero"]
                    if "TENANT#" in key["pk"]:
                        item["calls_remaining"] = 0
                elif ":delta" in values:
                    item["remaining_usd"] -= values[":delta"]
                elif ":refund" in values:
                    item["remaining_usd"] += values[":refund"]
                if "TENANT#" in key["pk"] and ":cost" in values:
                    item["calls_remaining"] -= 1
                elif "calls_remaining = calls_remaining - :one" in expression:
                    item["calls_remaining"] -= 1
        for value in puts:
            self.table.items[(value["pk"], value["sk"])] = value
        for value in deletes:
            self.table.items.pop((value["pk"], value["sk"]), None)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.resource = MemoryResource()
        self.client = AtomicClient(self.resource.table)
        self.registry = DynamoRegistry("registry-test", "2026-11", resource=self.resource,
                                       client=self.client, auth_table="auth-test", local_models={"local-model"})
        self.registry.create_model(Model("local-model", "ollama", Tier.TIER_3, "ACTIVE", True,
                                         True, NOW, NOW))
        self.registry.create_execution(Execution("run-1", "tenant-a", Feature.GENERAL_GUIDE,
                                                  "local-model", None, "SYNTHETIC", Decimal("0.2")))
        self.registry.create_limit("TENANT", "tenant-a", Decimal("1"), calls_remaining=1)
        self.registry.create_limit("PROVIDER", "ollama", Decimal("1"))
        self.registry.create_limit("PROJECT", "GLOBAL", Decimal("1"))
        self.service = GatewayService(self.registry)
        self.client.calls.clear()

    def _trial_model(self):
        return Model("candidate", "openai", Tier.TIER_2, "TRIAL", False, False, None, None, custom=True)

    def _candidate_regression(self, **overrides):
        evidence = dict(expected_version=1, actor="regression-runner", artifact_sha256="a" * 64,
                        criteria_sha256="b" * 64, evidence_sha256="c" * 64, passed=True)
        return self.registry.record_custom_model_regression("candidate", **(evidence | overrides))

    def test_custom_model_review_retains_every_revision_and_prevents_unpinned_dispatch(self):
        trial = self._trial_model()
        self.assertEqual(self.registry.register_custom_model(trial, artifact_sha256="a" * 64,
                                                             actor="registrar"), 1)
        self.assertEqual(self._candidate_regression(), 2)
        self.assertEqual(self.registry.approve_custom_model("candidate", expected_version=2, reviewer="reviewer"), 3)
        self.assertEqual(self.registry.activate_custom_model("candidate", expected_version=3, reviewer="operator"), 4)

        revisions = [self.registry.custom_model_review_revision("candidate", revision) for revision in range(1, 5)]
        self.assertEqual([row["state"] for row in revisions],
                         ["TRIAL", "REGRESSION_PASSED", "APPROVED", "ACTIVATION_RECORDED"])
        self.assertEqual([row["changed_by"] for row in revisions],
                         ["registrar", "regression-runner", "reviewer", "operator"])
        self.assertTrue(all(row["artifact_sha256"] == "a" * 64 for row in revisions))
        self.assertEqual(revisions[3]["regression_criteria_sha256"], "b" * 64)
        self.assertEqual(revisions[3]["regression_evidence_sha256"], "c" * 64)
        self.assertEqual(revisions[3]["approved_at"], revisions[2]["changed_at"])
        self.assertEqual(revisions[3]["activated_at"], revisions[3]["changed_at"])
        self.assertEqual(revisions[3]["approved_by"], "reviewer")
        model = self.registry.model("candidate")
        self.assertFalse(_active(model))
        self.assertTrue(_active(self.registry.model("local-model")))
        execution = Execution("unpinned", "tenant-a", Feature.GENERAL_GUIDE, "candidate", None,
                              "SYNTHETIC", Decimal(0))
        self.registry.create_execution(execution)
        policy = GatewayPolicy(self.registry)
        caller = Caller("business-api", "tenant-a")
        self.assertEqual(policy.authorize(caller, execution.execution_id).code, "MODEL_NOT_ACTIVE")
        self.resource.table.items[("MODEL#candidate", "META")]["state"] = "ACTIVE"
        self.assertEqual(policy.authorize(caller, execution.execution_id).code, "MODEL_NOT_ACTIVE")
        self.assertEqual(self.registry.custom_model_review_revision("candidate", 4)["state"], "ACTIVATION_RECORDED")

    def test_custom_model_review_fails_closed_on_bypass_and_unsuccessful_evidence(self):
        trial = self._trial_model()
        legacy = replace(trial, state="ACTIVE", approved_by="legacy-reviewer", regression_passed=True,
                         approved_at=NOW, activated_at=NOW)
        with self.assertRaises(ValueError):
            self.registry.create_model(legacy)
        with self.assertRaises(ValueError):
            self.registry.register_custom_model(legacy, artifact_sha256="a" * 64, actor="registrar")
        self.registry.register_custom_model(trial, artifact_sha256="a" * 64, actor="registrar")
        with self.assertRaises(RegistryConflict):
            self.registry.activate_custom_model("candidate", expected_version=1, reviewer="operator")
        with self.assertRaises(RegistryConflict):
            self._candidate_regression(artifact_sha256="d" * 64)
        with self.assertRaises(ValueError):
            self._candidate_regression(evidence_sha256="unvalidated report")
        current = self.resource.table.items[("MODEL#candidate", "META")]
        current["model_id"] = "mismatched"
        with self.assertRaises(RegistryConflict):
            self._candidate_regression()
        self.assertIsNone(self.registry.custom_model_review_revision("mismatched", 2))
        current["model_id"] = "candidate"
        self.assertEqual(self._candidate_regression(passed=False), 2)
        with self.assertRaises(RegistryConflict):
            self.registry.approve_custom_model("candidate", expected_version=2, reviewer="reviewer")
        self.assertIsNone(self.registry.custom_model_review_revision("candidate", 3))

        history = self.resource.table.items[("MODEL#candidate", "META")]
        self.resource.table.items[("MODEL#legacy", "META")] = {**history, "pk": "MODEL#legacy",
            "model_id": "legacy", "state": "ACTIVE", "regression_passed": True, "approved_at": NOW.isoformat(),
            "activated_at": NOW.isoformat(), "approved_by": "legacy-reviewer"}
        del self.resource.table.items[("MODEL#legacy", "META")]["review_schema"]
        self.assertTrue(_active(self.registry.model("legacy")))
        with self.assertRaises(RegistryConflict):
            self.registry.record_custom_model_regression("legacy", expected_version=2, actor="regression-runner",
                artifact_sha256="a" * 64, criteria_sha256="b" * 64, evidence_sha256="c" * 64, passed=True)

    def test_concurrent_custom_model_review_appends_only_the_winning_revision(self):
        self.registry.register_custom_model(self._trial_model(), artifact_sha256="a" * 64, actor="registrar")
        self._candidate_regression()

        def approve_as_winner():
            self.client.before_commit = None
            self.registry.approve_custom_model("candidate", expected_version=2, reviewer="winning-reviewer")

        self.client.before_commit = approve_as_winner
        with self.assertRaises(RegistryConflict):
            self.registry.approve_custom_model("candidate", expected_version=2, reviewer="stale-reviewer")
        with self.assertRaises(RegistryConflict):
            self.registry.approve_custom_model("candidate", expected_version=2, reviewer="winning-reviewer")
        self.assertEqual(self.registry.model("candidate").approved_by, "winning-reviewer")
        self.assertEqual(self.registry.custom_model_review_revision("candidate", 3)["changed_by"], "winning-reviewer")
        self.assertIsNone(self.registry.custom_model_review_revision("candidate", 4))
        shape = get_session().get_service_model("dynamodb").operation_model("TransactWriteItems").input_shape
        for transaction in self.client.calls:
            validate_parameters({"TransactItems": transaction}, shape)

    def test_active_principal_check_never_returns_authentication_record(self):
        for initialized in (False, True):
            self.registry.require_principal = initialized
            guard = self.registry._active_tenant_guard('tenant-a')['ConditionCheck']
            self.assertEqual(guard['ReturnValuesOnConditionCheckFailure'], 'NONE')
            self.assertEqual(guard['Key'], {'pk': {'S': 'USER#tenant-a'}})

    def test_execution_snapshot_contains_consistent_state_and_version(self):
        snapshot = self.registry.execution_snapshot('run-1')
        self.assertEqual(snapshot.execution.execution_id, 'run-1')
        self.assertEqual((snapshot.state, snapshot.version), ('PENDING', 1))
        self.assertIsNone(self.registry.execution_snapshot('unknown'))
        self.resource.table.items[('EXEC#run-1', 'META')]['state'] = 'FAILED'
        self.resource.table.items[('EXEC#run-1', 'META')]['version'] = 2
        snapshot = self.registry.execution_snapshot('run-1')
        self.assertEqual((snapshot.state, snapshot.version), ('FAILED', 2))

    def test_status_snapshot_rejects_foreign_and_concurrent_changes(self):
        snapshot, result = self.registry.execution_status_snapshot('run-1', 'tenant-a')
        self.assertEqual(snapshot.state, 'PENDING')
        self.assertIsNone(result)
        original = self.registry.execution_result
        def forbidden(_):
            raise AssertionError('foreign tenant must not read result')
        self.registry.execution_result = forbidden
        self.assertIsNone(self.registry.execution_status_snapshot('run-1', 'other'))
        def race(execution_id):
            self.resource.table.items[('EXEC#run-1', 'META')]['version'] += 1
            return original(execution_id)
        self.registry.execution_result = race
        with self.assertRaises(RegistryConflict):
            self.registry.execution_status_snapshot('run-1', 'tenant-a')
        self.registry.execution_result = lambda _: {'state': 'SUCCEEDED', 'response_text': 'unexpected'}
        with self.assertRaises(RegistryConflict):
            self.registry.execution_status_snapshot('run-1', 'tenant-a')

    def test_execution_binding_versions_reject_corrupt_values(self):
        item = self.resource.table.items[('EXEC#run-1', 'META')]
        for name in ('job_version', 'prior_job_version', 'jeyuk_source_revision', 'prior_source_revision'):
            for value in (Decimal('1.5'), Decimal('NaN'), '1', True, 0, -1):
                with self.subTest(field=name, value=value):
                    item[name] = value
                    with self.assertRaises(ValueError):
                        self.registry.execution_snapshot('run-1')
            item[name] = Decimal('2')
            self.assertEqual(getattr(self.registry.execution_snapshot('run-1').execution, name), 2)
            item[name] = None

    def test_terminal_status_requires_matching_result(self):
        item = self.resource.table.items[('EXEC#run-1', 'META')]
        for state in ('SUCCEEDED', 'FAILED'):
            with self.subTest(state=state):
                item['state'] = state
                self.registry.execution_result = lambda _: None
                with self.assertRaises(RegistryConflict):
                    self.registry.execution_status_snapshot('run-1', 'tenant-a')
                self.registry.execution_result = lambda _, state=state: {'state': state}
                snapshot, result = self.registry.execution_status_snapshot('run-1', 'tenant-a')
                self.assertEqual(snapshot.state, state)
                self.assertEqual(result['state'], state)

    def test_settlement_rejects_corrupt_execution_without_storing_response(self):
        execution = self.registry.execution('run-1')
        self.assertTrue(self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1').allowed)
        item = self.resource.table.items[('EXEC#run-1', 'META')]
        item['feature'] = 'INVALID'
        item['version'] += 1
        with self.assertRaises(RegistryConflict):
            self.registry.finish('run-1', succeeded=True, actual_cost_usd=Decimal('0'),
                                 response_text='synthetic', expected_execution=execution)
        self.assertIsNone(self.registry.execution_result('run-1'))

    def test_settlement_rejects_untrusted_guard_before_writing(self):
        execution = self.registry.execution('run-1')
        before = len(self.client.calls)
        with self.assertRaises(ValueError):
            self.registry.finish('run-1', succeeded=True, actual_cost_usd=Decimal('0'),
                                 response_text='synthetic', expected_execution=execution,
                                 recipe_source_guard=SimpleNamespace())
        self.assertEqual(len(self.client.calls), before)

    def recipe_execution(self):
        self.registry.create_model(Model("synthetic-tier1", "ollama", Tier.TIER_1, "ACTIVE", True,
                                         True, NOW, NOW))
        self.registry.local_models.add("synthetic-tier1")
        self.registry.create_execution(Execution("recipe-1", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "synthetic-tier1", None, "SYNTHETIC", Decimal("0")))
        self.resource.table.items[("LIMIT#2026-11#TENANT#tenant-a", "META")]["calls_remaining"] = 3
        self.assertTrue(self.service.prepare(Caller("business-api", "tenant-a"), "recipe-1").allowed)

    def test_transaction_token_stable_for_same_content_and_changes_with_parameters(self):
        original = [{"Update": {"Key": {"pk": {"S": "tenant"}}, "Version": {"N": "1"}}}]
        changed = [{"Update": {"Key": {"pk": {"S": "tenant"}}, "Version": {"N": "2"}}}]
        for operation in ("confirm", "reserve", "finish"):
            token = _transaction_token("registry-test", operation, "id", original)
            self.assertEqual(token, _transaction_token("registry-test", operation, "id", original))
            self.assertNotEqual(token, _transaction_token("registry-test", operation, "id", changed))

    def test_local_recipe_retries_debit_each_call_once_in_order(self):
        self.recipe_execution()
        caller = Caller("business-api", "tenant-a")
        self.assertFalse(self.service.prepare_local_recipe_retry(caller, "recipe-1", 3).allowed)
        self.assertTrue(self.service.prepare_local_recipe_retry(caller, "recipe-1", 2).allowed)
        self.assertFalse(self.service.prepare_local_recipe_retry(caller, "recipe-1", 2).allowed)
        self.assertTrue(self.service.prepare_local_recipe_retry(caller, "recipe-1", 3).allowed)
        self.assertEqual(self.registry.budget("tenant-a", "ollama").calls_remaining, 0)
        self.assertEqual(self.resource.table.items[("EXEC#recipe-1", "CALL#2")]["state"], "RESERVED")
        self.assertEqual(self.resource.table.items[("EXEC#recipe-1", "CALL#3")]["attempt"], 3)
        shape = get_session().get_service_model("dynamodb").operation_model("TransactWriteItems").input_shape
        validate_parameters({"TransactItems": self.client.calls[-1],
                             "ClientRequestToken": "11111111-1111-1111-1111-111111111111"}, shape)

    def test_retry_requires_active_authorization_and_atomic_limit(self):
        self.recipe_execution()
        caller = Caller("business-api", "tenant-a")
        self.assertFalse(self.service.prepare_local_recipe_retry(Caller("business-api", "tenant-b"),
                                                                "recipe-1", 2).allowed)
        model = self.resource.table.items[("MODEL#synthetic-tier1", "META")]
        model["state"] = "INACTIVE"
        model["version"] += 1
        self.assertFalse(self.service.prepare_local_recipe_retry(caller, "recipe-1", 2).allowed)
        model["state"] = "ACTIVE"
        model["version"] += 1
        tenant = self.resource.table.items[("LIMIT#2026-11#TENANT#tenant-a", "META")]
        self.client.before_commit = lambda: tenant.update({"calls_remaining": 0, "version": tenant["version"] + 1})
        self.assertFalse(self.service.prepare_local_recipe_retry(caller, "recipe-1", 2).allowed)
        self.assertNotIn(("EXEC#recipe-1", "CALL#2"), self.resource.table.items)

    def test_local_recipe_executes_retries_and_stores_only_validated_result(self):
        self.recipe_execution()
        # Use a fresh pending execution; recipe_execution already reserved recipe-1.
        self.registry.create_execution(Execution("recipe-2", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "synthetic-tier1", None, "SYNTHETIC", Decimal("0")))
        self.resource.table.items[("LIMIT#2026-11#TENANT#tenant-a", "META")]["calls_remaining"] = 3
        class FakeOllama:
            calls = 0
            async def structured_chat(self, model, messages, schema):
                self.calls += 1
                text = "invalid secret" if self.calls < 3 else '{"temperature_c":170,"duration_seconds":300}'
                return OllamaResult(text, 1, 1)
        model = FakeOllama()
        outcome = asyncio.run(self.service.execute_local_recipe(Caller("business-api", "tenant-a"), "recipe-2",
            evidence=Evidence("COMPLETE", "PASSED", True, False), baseline=TonkatsuBaseline("STANDARD", 300),
            context={"menu": "synthetic"}, ollama=model))
        self.assertEqual((outcome.state, model.calls), ("SUCCEEDED", 3))
        self.assertIn('"status":"NEEDS_REVIEW"', outcome.response_text)
        self.assertNotIn("invalid secret", str(self.resource.table.items))
        self.assertEqual(self.registry.budget("tenant-a", "ollama").calls_remaining, 0)

    def test_jeyuk_source_guard_is_required_and_discards_changed_source_result(self):
        self.recipe_execution()
        self.registry.create_execution(Execution("recipe-jeyuk", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "synthetic-tier1", None, "SYNTHETIC", Decimal("0")))
        class FakeOllama:
            calls = 0
            async def structured_chat(self, *_args):
                self.calls += 1
                return OllamaResult('{"temperature_c":200,"rpm":30,"duration_seconds":480,"load_kg":1.8,"vegetable_interval_seconds":60,"sauce_interval_seconds":60}', 1, 1)
        model = FakeOllama()
        args = dict(evidence=Evidence("COMPLETE", "PASSED", True, False),
                    baseline=JeyukBaseline("SMALL", Decimal("200"), Decimal("30"), 480, Decimal("1.8"), 60, 60, False),
                    context={}, ollama=model)
        caller = Caller("business-api", "tenant-a")
        unavailable = asyncio.run(self.service.execute_local_recipe(caller, "recipe-jeyuk", **args))
        self.assertEqual((unavailable.state, unavailable.error_code, model.calls), ("DENIED", "SOURCE_GUARD_UNAVAILABLE", 0))
        self.service.recipe_source_guard = SimpleNamespace(verify=lambda _execution: False)
        stale = asyncio.run(self.service.execute_local_recipe(caller, "recipe-jeyuk", **args))
        self.assertEqual((stale.state, stale.error_code, model.calls), ("DENIED", "SOURCE_SCOPE_UNAVAILABLE", 0))
        other_execution = Execution("other", "tenant-a", Feature.RECIPE_CORRECTION,
                                    "synthetic-tier1", None, "SYNTHETIC", Decimal("0"))
        def unexpected(*_args):
            raise AssertionError('different execution must not access source')
        self.service.recipe_source_guard = BoundRecipeSourceGuard(SimpleNamespace(verify_scoped=unexpected),
                                                                  other_execution, ('a', 'b'), ('c', 'd'))
        wrong_scope = asyncio.run(self.service.execute_local_recipe(caller, "recipe-jeyuk", **args))
        self.assertEqual((wrong_scope.state, wrong_scope.error_code, model.calls),
                         ("DENIED", "SOURCE_SCOPE_UNAVAILABLE", 0))

    def test_recipe_tier_and_missing_evidence_do_not_invoke_model(self):
        self.registry.create_execution(Execution("recipe-3", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "local-model", None, "SYNTHETIC", Decimal("0")))
        class NeverOllama:
            async def structured_chat(self, *args):
                raise AssertionError("model must not be called")
        args = dict(baseline=TonkatsuBaseline("STANDARD", 300), context={}, ollama=NeverOllama())
        caller = Caller("business-api", "tenant-a")
        denied = asyncio.run(self.service.execute_local_recipe(caller, "recipe-3",
            evidence=Evidence("COMPLETE", "PASSED", True, False), **args))
        self.assertEqual((denied.state, denied.error_code), ("DENIED", "TIER_NOT_ALLOWED"))
        missing = asyncio.run(self.service.execute_local_recipe(caller, "recipe-3",
            evidence=Evidence("UNKNOWN", "NOT_MEASURED", None, None), **args))
        self.assertEqual(missing.state, "INDETERMINATE")
        self.assertEqual(self.registry.execution_state("recipe-3"), "PENDING")

    def test_bound_source_guard_with_untrusted_inner_guard_cannot_invoke_model(self):
        self.recipe_execution()
        execution = Execution('recipe-bound', 'tenant-a', Feature.RECIPE_CORRECTION,
                              'synthetic-tier1', None, 'SYNTHETIC', Decimal('0'))
        self.registry.create_execution(execution)
        checks = []
        class ScopedGuard:
            def verify_scoped(self, value, jobs, sources):
                checks.append((value, jobs, sources))
                return True
        jobs, sources = ('job-current', 'job-prior'), ('source-current', 'source-prior')
        self.service.recipe_source_guard = BoundRecipeSourceGuard(ScopedGuard(), execution, jobs, sources)
        class FakeOllama:
            calls = 0
            async def structured_chat(self, *_args):
                self.calls += 1
                return OllamaResult('{"temperature_c":200,"rpm":30,"duration_seconds":480,"load_kg":1.8,"vegetable_interval_seconds":60,"sauce_interval_seconds":60}', 1, 1)
        model = FakeOllama()
        result = asyncio.run(self.service.execute_local_recipe(Caller('business-api', 'tenant-a'), 'recipe-bound',
            evidence=Evidence('COMPLETE', 'PASSED', True, False),
            baseline=JeyukBaseline('SMALL', Decimal('200'), Decimal('30'), 480, Decimal('1.8'), 60, 60, False),
            context={}, ollama=model))
        self.assertEqual((result.state, result.error_code, model.calls), ('DENIED', 'SOURCE_SCOPE_UNAVAILABLE', 0))
        self.assertEqual(checks, [])

    def test_general_execution_paths_cannot_bypass_recipe_output_guard(self):
        self.registry.create_execution(Execution("recipe-guard", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "local-model", None, "SYNTHETIC", Decimal("0")))
        caller = Caller("business-api", "tenant-a")
        result = asyncio.run(self.service.execute_local(caller, "recipe-guard", "prompt", None))
        self.assertEqual((result.state, result.error_code), ("DENIED", "STRUCTURED_RECIPE_REQUIRED"))
        external = GatewayService(self.registry, vault=object(), provider=object())
        result = asyncio.run(external.execute_external(caller, "recipe-guard", "prompt"))
        self.assertEqual((result.state, result.error_code), ("DENIED", "STRUCTURED_RECIPE_REQUIRED"))
        self.assertEqual(self.registry.execution_state("recipe-guard"), "PENDING")

    def test_retry_limit_and_safety_rejection_never_return_raw_output(self):
        self.registry.create_model(Model("synthetic-tier1", "ollama", Tier.TIER_1, "ACTIVE", True,
                                         True, NOW, NOW))
        self.registry.local_models.add("synthetic-tier1")
        class FakeOllama:
            def __init__(self, output): self.output, self.calls = output, 0
            async def structured_chat(self, *args):
                self.calls += 1
                return OllamaResult(self.output, 1, 1)
        caller = Caller("business-api", "tenant-a")
        args = dict(evidence=Evidence("COMPLETE", "PASSED", True, False),
                    baseline=TonkatsuBaseline("STANDARD", 300), context={})
        for execution_id, raw, expected in (("limited", "secret-invalid", "LIMIT_ACTION_REQUIRED"),
                ("unsafe", '{"temperature_c":300,"duration_seconds":300}', "LIMIT_CHECK_FAILED")):
            self.registry.create_execution(Execution(execution_id, "tenant-a", Feature.RECIPE_CORRECTION,
                                                       "synthetic-tier1", None, "SYNTHETIC", Decimal("0")))
            tenant = self.resource.table.items[("LIMIT#2026-11#TENANT#tenant-a", "META")]
            tenant["calls_remaining"] = 1
            model = FakeOllama(raw)
            outcome = asyncio.run(self.service.execute_local_recipe(caller, execution_id, ollama=model, **args))
            self.assertEqual((outcome.state, outcome.error_code, model.calls), ("FAILED", expected, 1))
            self.assertIsNone(outcome.response_text)
            self.assertNotIn(raw, str(self.registry.execution_result(execution_id)))

    def test_trial_limit_concurrent_creation_never_resets_an_existing_limit(self):
        def create(_):
            self.registry.ensure_trial_tenant_limit("new-customer", Decimal("0"), 2)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(create, range(40)))
        key = ("LIMIT#2026-11#TENANT#new-customer", "META")
        item = self.resource.table.items[key]
        self.assertEqual(item["calls_remaining"], 2)
        item["calls_remaining"] = 0
        item["version"] = 9
        create(0)
        self.assertEqual(item["calls_remaining"], 0)
        self.assertEqual(item["version"], 9)
        self.registry.period = "2026-12"
        create(0)
        self.assertEqual(self.resource.table.items[("LIMIT#2026-12#TENANT#new-customer", "META")]["calls_remaining"], 2)
        self.assertEqual(item["calls_remaining"], 0)
        with self.assertRaises(ValueError):
            self.registry.ensure_trial_tenant_limit("x", Decimal("NaN"), 1)

    def test_execution_id_reads_durable_records_and_claims_limits_once(self):
        self.assertEqual(self.registry.execution("run-1").tenant_id, "tenant-a")
        decision = self.service.prepare(Caller("business-api", "tenant-a"), "run-1")
        self.assertTrue(decision.allowed)
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")
        self.assertEqual(self.registry.budget("tenant-a", "ollama").calls_remaining, 0)
        self.assertEqual(self.registry.budget("tenant-a", "ollama").project_remaining_usd,
                         Decimal("0.8"))
        self.assertEqual(self.service.prepare(Caller("business-api", "tenant-a"), "run-1").code,
                         "LIMIT_EXCEEDED")
        self.registry.finish("run-1", succeeded=True, actual_cost_usd=Decimal("0.1"),
                             response_text="합성 조리 안내")
        self.assertEqual(self.registry.execution_state("run-1"), "SUCCEEDED")
        self.assertEqual(self.registry.execution_result("run-1")["response_text"], "합성 조리 안내")
        self.assertEqual(self.registry.budget("tenant-a", "ollama").project_remaining_usd,
                         Decimal("0.9"))

    def test_transaction_request_matches_dynamodb_api_shape(self):
        self.assertTrue(self.service.prepare(Caller("business-api", "tenant-a"), "run-1").allowed)
        shape = get_session().get_service_model("dynamodb").operation_model(
            "TransactWriteItems").input_shape
        validate_parameters({"TransactItems": self.client.calls[-1],
                             "ClientRequestToken": "11111111-1111-1111-1111-111111111111"}, shape)

    def test_cost_above_reservation_is_recorded_and_freezes_all_limits(self):
        self.assertTrue(self.service.prepare(Caller("business-api", "tenant-a"), "run-1").allowed)
        self.registry.finish("run-1", succeeded=True, actual_cost_usd=Decimal("2"),
                             response_text="requires reconciliation")
        self.assertEqual(self.registry.execution_state("run-1"), "SUCCEEDED")
        self.assertEqual(self.registry.execution_result("run-1")["unreconciled_usd"],
                         Decimal("1.8"))
        self.assertEqual(self.registry.execution_result("run-1")["settlement_status"],
                         "REVIEW_REQUIRED")
        self.assertEqual(self.registry.budget("tenant-a", "ollama").calls_remaining, 0)
        self.assertEqual(self.registry.budget("tenant-a", "ollama").project_remaining_usd,
                         Decimal("0"))

    def test_late_block_after_cost_race_keeps_execution_reserved_for_reconciliation(self):
        self.assertTrue(self.service.prepare(Caller("business-api", "tenant-a"), "run-1").allowed)
        project = self.resource.table.items[("LIMIT#2026-11#PROJECT#GLOBAL", "META")]

        def change_before_settlement():
            self.client.auth_states["USER#tenant-a"]["suspended"] = True
            project["version"] += 1

        self.client.before_commit = change_before_settlement
        calls_before = len(self.client.calls)
        with self.assertRaises(RegistryConflict):
            self.registry.finish("run-1", succeeded=True, actual_cost_usd=Decimal("0.1"),
                                 response_text="synthetic ignored response")
        self.assertEqual(len(self.client.calls), calls_before + 1)
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.resource.table.items)

    def test_local_response_after_lock_is_not_returned(self):
        class ModelClient:
            async def generate(_self, model_id, prompt):
                self.assertEqual((model_id, prompt), ("local-model", "synthetic prompt"))
                self.client.auth_states["USER#tenant-a"]["deletion_lock_request"] = "synthetic-lock"
                return OllamaResult("synthetic local response", 1, 2)

        result = asyncio.run(self.service.execute_local(Caller("business-api", "tenant-a"),
                                                        "run-1", "synthetic prompt", ModelClient()))
        self.assertEqual((result.state, result.error_code, result.response_text), ("FAILED", "ACCOUNT_UNAVAILABLE", None))
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertEqual(self.registry.budget("tenant-a", "ollama").project_remaining_usd, Decimal("1"))

    def test_tenant_mismatch_cannot_consume_budget(self):
        self.assertEqual(self.service.prepare(Caller("business-api", "tenant-b"), "run-1").code,
                         "EXECUTION_NOT_FOUND")
        self.assertFalse(self.client.calls)

    def test_authorized_execution_change_before_claim_is_rejected(self):
        original = self.registry.execution
        reads = 0

        def racing_read(execution_id):
            nonlocal reads
            reads += 1
            if reads == 2:
                self.resource.table.items[("EXEC#run-1", "META")]["version"] += 1
            return original(execution_id)

        self.registry.execution = racing_read
        decision = self.service.prepare(Caller("business-api", "tenant-a"), "run-1")
        self.assertEqual(decision.code, "EXECUTION_CONFLICT_OR_LIMIT_EXCEEDED")
        self.assertFalse(self.client.calls)

    def test_concurrent_limit_change_cancels_entire_reservation(self):
        key = ("LIMIT#2026-11#PROJECT#GLOBAL", "META")
        self.client.before_commit = lambda: self.resource.table.items[key].update(
            {"remaining_usd": Decimal("0"), "version": 2})
        decision = self.service.prepare(Caller("business-api", "tenant-a"), "run-1")
        self.assertEqual(decision.code, "EXECUTION_CONFLICT_OR_LIMIT_EXCEEDED")
        self.assertEqual(self.registry.execution_state("run-1"), "PENDING")
        self.assertEqual(self.registry.budget("tenant-a", "ollama").calls_remaining, 1)

    def test_reservation_token_tracks_transaction_parameters(self):
        tokens = []
        def reject(*, TransactItems, ClientRequestToken):
            tokens.append(ClientRequestToken)
            raise TransactionCanceledException()
        self.client.transact_write_items = reject
        for _ in range(2):
            self.registry.begin_request()
            execution = self.registry.execution("run-1")
            self.registry.budget("tenant-a", "ollama")
            with self.assertRaises(RegistryConflict):
                self.registry.reserve(execution, "ollama")
        self.assertEqual(tokens[0], tokens[1])
        self.resource.table.items[("LIMIT#2026-11#PROJECT#GLOBAL", "META")]["version"] += 1
        self.registry.begin_request()
        execution = self.registry.execution("run-1")
        self.registry.budget("tenant-a", "ollama")
        with self.assertRaises(RegistryConflict):
            self.registry.reserve(execution, "ollama")
        self.assertNotEqual(tokens[0], tokens[2])

    def test_credential_registry_accepts_only_vault_reference(self):
        credential = Credential("key-1", "tenant-a", "openai", "ACTIVE", None)
        with self.assertRaises(ValueError):
            self.registry.create_credential(credential, vault_ref="plaintext-key")
        self.registry.create_credential(credential, vault_ref="vault:tenant-a/key-1")
        stored = self.registry.credential("key-1")
        self.assertEqual(stored.vault_ref, "vault:tenant-a/key-1")
        self.assertEqual(stored.tenant_id, credential.tenant_id)
        self.assertNotIn("plaintext", str(self.resource.table.items))

    def test_external_execution_reads_model_credential_and_consent_records(self):
        self.registry.create_model(Model("external-model", "openai", Tier.TIER_3,
                                         "ACTIVE", False, True, NOW, NOW))
        self.registry.create_credential(Credential("credential-a", "tenant-a", "openai",
                                                    "ACTIVE", None), vault_ref="vault:tenant-a/a")
        self.registry.create_consent(Consent("consent-a", "run-2", "tenant-a", "external-model",
                                              "EXTERNAL_TRANSFER", "notice-v1", NOW,
                                              transmission_location="EXTERNAL",
                                              estimated_cost_usd=Decimal("0.3")))
        self.registry.create_execution(Execution("run-2", "tenant-a", Feature.GENERAL_GUIDE,
                                                 "external-model", "credential-a", "SYNTHETIC",
                                                 Decimal("0.3"),
                                                 external_transfer_consent_id="consent-a"))
        self.registry.create_limit("PROVIDER", "openai", Decimal("1"))
        decision = self.service.prepare(Caller("business-api", "tenant-a"), "run-2")
        self.assertTrue(decision.allowed)
        self.assertEqual(self.registry.execution_state("run-2"), "RESERVED")
        checked = [item["ConditionCheck"] for item in self.client.calls[-1]
                   if "ConditionCheck" in item]
        self.assertEqual(len(checked), 4)

    def test_reservation_rejects_lock_acquired_during_authorization(self):
        self.client.before_commit = lambda: setattr(self.client, 'auth_states', {
            'USER#tenant-a': {'deletion_lock_request': 'synthetic'}})
        decision = self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1')
        self.assertFalse(decision.allowed)
        self.assertEqual(self.registry.execution_state('run-1'), 'PENDING')
        self.assertEqual(self.registry.budget('tenant-a', 'ollama').calls_remaining, 1)

    def test_missing_principal_state_allows_normal_new_work_and_reservation(self):
        self.client.auth_states = {}
        self.registry.create_execution(Execution('new-run', 'tenant-a', Feature.GENERAL_GUIDE,
            'local-model', None, 'SYNTHETIC', Decimal('0')))
        decision = self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1')
        self.assertTrue(decision.allowed)
        self.assertEqual(self.registry.execution_state('run-1'), 'RESERVED')
        self.assertIn(('ACTIVE#tenant-a', 'EXEC#run-1'), self.resource.table.items)

    def test_initialized_mode_blocks_absent_and_invalid_principals_without_creating_records(self):
        self.registry.require_principal = True
        for state in (None, {}, {'epoch': -1}, {'epoch': True}, {'epoch': '0'}, {'epoch': 2**63}):
            self.client.auth_states = {} if state is None else {'USER#tenant-a': state}
            with self.subTest(state=state), self.assertRaises(RegistryConflict):
                self.registry.create_execution(Execution('new-run', 'tenant-a', Feature.GENERAL_GUIDE,
                    'local-model', None, 'SYNTHETIC', Decimal('0')))
            self.assertNotIn(('EXEC#new-run', 'META'), self.resource.table.items)

    def test_initialized_reservation_rechecks_principal_after_authorization(self):
        self.registry.require_principal = True
        self.client.auth_states = {'USER#tenant-a': {'epoch': 0}}
        self.client.before_commit = lambda: self.client.auth_states.clear()
        self.assertFalse(self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1').allowed)
        self.assertEqual(self.registry.execution_state('run-1'), 'PENDING')
        self.assertEqual(self.registry.budget('tenant-a', 'ollama').calls_remaining, 1)
        self.assertNotIn(('ACTIVE#tenant-a', 'EXEC#run-1'), self.resource.table.items)

    def test_initialized_mode_allows_valid_principal_and_retains_terminal_settlement(self):
        self.registry.require_principal = True
        self.client.auth_states = {'USER#tenant-a': {'epoch': 0}}
        self.assertTrue(self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1').allowed)
        self.client.auth_states.clear()
        self.assertFalse(self.registry.finish('run-1', succeeded=False, actual_cost_usd=Decimal('0'),
                                             error_code='SYNTHETIC_FAILURE'))
        self.assertEqual(self.registry.execution_state('run-1'), 'FAILED')
        self.assertIsNone(self.registry.execution_result('run-1'))
        self.assertNotIn(('ACTIVE#tenant-a', 'EXEC#run-1'), self.resource.table.items)

    def test_locked_tenant_cannot_create_execution_quote_or_new_limit(self):
        self.client.auth_states = {'USER#tenant-a': {'deletion_lock_request': 'synthetic'},
                                   'USER#other-locked': {'deletion_lock_request': 'synthetic'}}
        execution = Execution('new-run', 'tenant-a', Feature.GENERAL_GUIDE, 'local-model', None,
                              'SYNTHETIC', Decimal('0'))
        with self.assertRaises(RegistryConflict):
            self.registry.create_execution(execution)
        with self.assertRaises(RegistryConflict):
            self.registry.create_quote('new-quote', {'tenant_id': 'tenant-a'})
        with self.assertRaises(RegistryConflict):
            self.registry.ensure_trial_tenant_limit('other-locked', Decimal('0'), 1)
        self.assertNotIn(('EXEC#new-run', 'META'), self.resource.table.items)
        self.assertNotIn(('QUOTE#new-quote', 'META'), self.resource.table.items)

    def test_local_retry_rejects_deletion_lock(self):
        self.recipe_execution()
        self.client.auth_states = {'USER#tenant-a': {'suspended': True}}
        decision = self.service.prepare_local_recipe_retry(Caller('business-api', 'tenant-a'), 'recipe-1', 2)
        self.assertFalse(decision.allowed)
        self.assertNotIn(('EXEC#recipe-1', 'CALL#2'), self.resource.table.items)

    def test_active_marker_survives_lock_until_settlement(self):
        self.assertTrue(self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1').allowed)
        marker = ('ACTIVE#tenant-a', 'EXEC#run-1')
        self.assertIn(marker, self.resource.table.items)
        self.client.auth_states = {'USER#tenant-a': {'deletion_lock_request': 'synthetic'}}
        self.assertFalse(self.registry.finish('run-1', succeeded=True, actual_cost_usd=Decimal('0.1'), response_text='synthetic'))
        self.assertNotIn(marker, self.resource.table.items)
        self.assertEqual(self.registry.execution_state('run-1'), 'FAILED')
        self.assertIsNone(self.registry.execution_result('run-1'))

    def test_active_marker_remains_if_settlement_fails(self):
        self.assertTrue(self.service.prepare(Caller('business-api', 'tenant-a'), 'run-1').allowed)
        marker = ('ACTIVE#tenant-a', 'EXEC#run-1')
        self.client.before_commit = lambda: self.resource.table.items[
            ('LIMIT#2026-11#TENANT#tenant-a', 'META')].update(version=999)
        with self.assertRaises(RegistryConflict):
            self.registry.finish('run-1', succeeded=True, actual_cost_usd=Decimal('0.1'), response_text='synthetic')
        self.assertIn(marker, self.resource.table.items)


    def test_combi_generation_cannot_activate_without_authenticated_source_handoff(self):
        import copy
        from unittest.mock import AsyncMock
        from test_combi_recommendation import baseline
        self.recipe_execution()
        self.registry.create_execution(Execution("recipe-combi", "tenant-a", Feature.RECIPE_CORRECTION,
                                                  "synthetic-tier1", None, "SYNTHETIC", Decimal("0")))
        before = copy.deepcopy(self.resource.table.items)
        model = AsyncMock()
        for menu in ('RICE', 'MACKEREL'):
            result = asyncio.run(self.service.execute_local_recipe(Caller('business-api','tenant-a'), 'recipe-combi',
                evidence=Evidence('COMPLETE','PASSED',True,False), baseline=baseline(menu), context={}, ollama=model))
            self.assertEqual((result.state,result.error_code),('DENIED','COMBI_SOURCE_SCOPE_UNAVAILABLE'))
            self.assertEqual(self.resource.table.items,before)
        model.structured_chat.assert_not_called()


    def test_stored_fryer_binding_cannot_use_unscoped_registry_operations(self):
        import copy

        ordinary = self.registry.execution("run-1")
        row = self.resource.table.items[("EXEC#run-1", "META")]
        row["tonkatsu_binding"] = {"schema_version": "tonkatsu-execution-binding-v1"}
        before = copy.deepcopy(self.resource.table.items)
        self.assertIsNone(self.registry.execution("run-1"))
        self.assertIsNone(self.registry.execution_snapshot("run-1"))
        with self.assertRaisesRegex(RegistryConflict, "dedicated guarded path"):
            self.registry.reserve(ordinary, "ollama")
        self.assertEqual(self.resource.table.items, before)


    def test_fryer_reserve_retry_and_finish_use_one_guarded_transaction(self):
        from copy import deepcopy
        from datetime import timedelta
        from dataclasses import asdict
        from unittest.mock import Mock
        from uuid import uuid4

        from foodtech_ai_gateway.tonkatsu_read_handoff import ReceivedTonkatsuReads
        from foodtech_ai_gateway.tonkatsu_transaction_conditions import TonkatsuTransactionConditions
        from foodtech_contracts.prior_history_witness import PriorHistoryWitness
        from foodtech_contracts.tonkatsu_execution_binding import BINDING_SCHEMA, TonkatsuExecutionBinding, TonkatsuJobReference
        from foodtech_contracts.tonkatsu_prior_history import TonkatsuPriorHistoryWitness, fryer_stream
        from foodtech_contracts.tonkatsu_read_handoff import TonkatsuReadHandoff, scope_sha256
        from foodtech_contracts.tonkatsu_read_scope import TonkatsuReadScope

        self.registry.table_name = "foodtech-ai-execution-registry-dev"
        execution_id = str(uuid4())
        current, prior = str(uuid4()), str(uuid4())
        binding = TonkatsuExecutionBinding(TonkatsuJobReference(current, 2, 7), TonkatsuJobReference(prior, 3, 8), 0)
        history = PriorHistoryWitness("tenant-a", current, prior, (2, 3), 0, 2, 3, 4, str(uuid4()),
                                      "a" * 64, "b" * 64, 2, "a" * 64, "c" * 64)
        streams = tuple(fryer_stream({"source_id": "synthetic-rest", "device_id": "mockprofile-100-a-001",
                                      "batch_id": f"batch-a-{suffix}"}) for suffix in ("one", "two"))
        now = NOW
        witness = TonkatsuPriorHistoryWitness(history, streams, int(NOW.timestamp()) - 60,
                                              int(NOW.timestamp()) + 300)
        scope = TonkatsuReadScope(execution_id, 1, binding, witness)
        frame = TonkatsuReadHandoff(scope_digest=scope_sha256(scope),
            role="arn:aws:iam::123456789012:role/foodtech-tonkatsu-source-read-dev",
            assumed_role="arn:aws:sts::123456789012:assumed-role/foodtech-tonkatsu-source-read-dev/tonkatsu-" + uuid4().hex,
            expires=NOW + timedelta(seconds=120), credentials=("synthetic-access", "synthetic-secret", "synthetic-token"),
            clock=lambda: now)
        guard = ReceivedTonkatsuReads(frame, scope, lambda: scope, Mock(), "dev")
        key = "EXEC#" + execution_id
        limit = self.resource.table.items["LIMIT#2026-11#TENANT#tenant-a", "META"]
        limit["calls_remaining"] = 3
        self.registry.auth_table = "foodtech-auth-sessions-dev"
        self.resource.table.items["MODEL#local-model", "META"]["tier"] = "TIER_1"
        creation = TonkatsuTransactionConditions(scope=scope, account="123456789012", stage="dev",
                                                clock=lambda: now.timestamp())
        original = self.client.transact_write_items
        history_checks_present = []
        source_changed = False
        operation = get_session().get_service_model("dynamodb").operation_model("TransactWriteItems")

        def transact(*, TransactItems, ClientRequestToken):
            validate_parameters({"TransactItems": TransactItems, "ClientRequestToken": ClientRequestToken}, operation.input_shape)
            source_checks = [action["ConditionCheck"] for action in TransactItems if "ConditionCheck" in action
                             and action["ConditionCheck"]["TableName"] != self.registry.table_name]
            if all("ConditionCheck" in action for action in TransactItems):
                self.assertEqual(len(source_checks), 9)
                self.assertEqual(len(TransactItems), 10)
                execution_check = TransactItems[-1]["ConditionCheck"]
                self.assertEqual(execution_check["TableName"], self.registry.table_name)
                self.assertEqual(execution_check["Key"]["pk"], {"S": key})
                self.assertIn("tonkatsu_binding", execution_check["ExpressionAttributeNames"].values())
                if source_changed:
                    raise TransactionCanceledException()
                return
            if "Put" in TransactItems[-1] and len(TransactItems) == 14:
                self.assertEqual(len(source_checks), 9)
                self.assertEqual({action["ConditionCheck"]["Key"]["pk"]["S"] for action in TransactItems[9:-1]},
                    {"MODEL#local-model", "LIMIT#2026-11#TENANT#tenant-a",
                     "LIMIT#2026-11#PROVIDER#ollama", "LIMIT#2026-11#PROJECT#GLOBAL"})
                self.assertEqual(TransactItems[-1]["Put"]["ReturnValuesOnConditionCheckFailure"], "NONE")
                if source_changed:
                    raise TransactionCanceledException()
                return original(TransactItems=TransactItems[9:], ClientRequestToken=ClientRequestToken)
            history_checks_present.append(len(source_checks))
            updates = [action["Update"] for action in TransactItems if "Update" in action
                       and action["Update"]["Key"]["pk"] == {"S": key}]
            self.assertEqual(len(updates), 1)
            self.assertIn("tonkatsu_binding", updates[0]["ExpressionAttributeNames"].values())
            if source_checks:
                self.assertEqual(len(source_checks), 9)
                self.assertEqual(sum(check["Key"]["pk"] == {"S": "USER#tenant-a"} for check in source_checks), 1)
                self.assertEqual(sum(check["TableName"] == "foodtech-data-flow-dev" for check in source_checks), 2)
                if source_changed:
                    raise TransactionCanceledException()
            # The existing in-memory writer applies registry mutations after
            # this fixture supplies the outcome of the external conditions.
            registry_items = [action for action in TransactItems if "ConditionCheck" not in action
                              or action["ConditionCheck"]["TableName"] == self.registry.table_name]
            original(TransactItems=registry_items, ClientRequestToken=ClientRequestToken)

        self.client.transact_write_items = transact
        limit["calls_remaining"] = 0
        with self.assertRaisesRegex(RegistryConflict, "limits unavailable"):
            self.registry.create_tonkatsu_execution(creation, model_id="local-model")
        self.assertNotIn((key, "META"), self.resource.table.items)
        limit["calls_remaining"] = 3
        source_changed = True
        with self.assertRaisesRegex(RegistryConflict, "inputs changed"):
            self.registry.create_tonkatsu_execution(creation, model_id="local-model")
        self.assertNotIn((key, "META"), self.resource.table.items)
        source_changed = False
        execution = self.registry.create_tonkatsu_execution(creation, model_id="local-model")
        row = self.resource.table.items[key, "META"]
        self.assertEqual(row["tonkatsu_binding"], {"schema_version": BINDING_SCHEMA, **asdict(binding)})
        self.assertEqual((row["state"], row["version"], limit["calls_remaining"]), ("PENDING", 1, 3))
        self.assertEqual(self.registry.tonkatsu_execution(execution_id, guard, completed_calls=0), execution)
        with self.assertRaisesRegex(RegistryConflict, "inputs changed"):
            self.registry.create_tonkatsu_execution(creation, model_id="local-model")
        self.registry.tonkatsu_execution(execution_id, guard, completed_calls=0)
        self.registry.model("local-model")
        self.registry.budget("tenant-a", "ollama")
        before = deepcopy(self.resource.table.items)
        source_changed = True
        with self.assertRaises(RegistryConflict):
            self.registry.reserve(execution, "ollama", tonkatsu_source_guard=guard)
        self.assertEqual(self.resource.table.items, before)
        source_changed = False
        self.registry.reserve(execution, "ollama", tonkatsu_source_guard=guard)
        self.registry.model("local-model")
        self.registry.budget("tenant-a", "ollama")
        self.assertEqual(self.registry.tonkatsu_execution(execution_id, guard, completed_calls=1), execution)
        self.registry.reserve_local_retry(execution, 2, tonkatsu_source_guard=guard)
        self.assertEqual(self.registry.tonkatsu_execution(execution_id, guard, completed_calls=2), execution)
        reserved_rows = deepcopy(self.resource.table.items)
        self.assertTrue(self.registry.verify_tonkatsu_execution(execution, guard, completed_calls=2))
        source_changed = True
        self.assertFalse(self.registry.verify_tonkatsu_execution(execution, guard, completed_calls=2))
        self.assertEqual(self.resource.table.items, reserved_rows)
        source_changed = False
        self.registry.finish(execution_id, succeeded=True, actual_cost_usd=Decimal(0), response_text="verified",
                             expected_execution=execution, tonkatsu_source_guard=guard)
        self.assertEqual(self.resource.table.items[key, "RESULT"]["response_text"], "verified")
        self.assertNotIn(("ACTIVE#tenant-a", key), self.resource.table.items)
        status, registered_binding, result = self.registry.tonkatsu_status_snapshot(
            execution_id, owner="tenant-a", epoch=0, job_id=current)
        self.assertEqual(registered_binding, binding)
        self.assertEqual((status.state, result["response_text"]), ("SUCCEEDED", "verified"))
        for owner, epoch, job in (("foreign", 0, current), ("tenant-a", 1, current), ("tenant-a", 0, prior)):
            self.assertIsNone(self.registry.tonkatsu_status_snapshot(execution_id, owner=owner, epoch=epoch, job_id=job))
        self.assertIsNone(self.registry.execution_status_snapshot(execution_id, "tenant-a"))
        self.resource.table.items[key, "RESULT"]["provider"] = "wrong-provider"
        with self.assertRaises(RegistryConflict):
            self.registry.tonkatsu_status_snapshot(execution_id, owner="tenant-a", epoch=0, job_id=current)
        # Replay the same fixture from its reserved state to test the race and failure branch.
        self.resource.table.items = reserved_rows
        source_changed = True
        with self.assertRaises(RegistryConflict):
            self.registry.finish(execution_id, succeeded=True, actual_cost_usd=Decimal(0), response_text="stale",
                                 expected_execution=execution, tonkatsu_source_guard=guard)
        self.assertNotIn((key, "RESULT"), self.resource.table.items)
        now += timedelta(seconds=130)
        self.registry.finish(execution_id, succeeded=False, actual_cost_usd=Decimal(0), error_code="SOURCE_SCOPE_CHANGED",
                             expected_execution=execution, tonkatsu_source_guard=guard)
        result = self.resource.table.items[key, "RESULT"]
        self.assertEqual(result["state"], "FAILED")
        self.assertIsNone(result["response_text"])
        self.assertNotIn(("ACTIVE#tenant-a", key), self.resource.table.items)
        self.assertEqual(history_checks_present, [9, 9, 9, 9, 9, 0])


if __name__ == "__main__":
    unittest.main()
