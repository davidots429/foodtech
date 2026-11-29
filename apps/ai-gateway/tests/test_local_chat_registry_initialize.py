from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from botocore.exceptions import ReadTimeoutError
from botocore.session import get_session
from botocore.validate import validate_parameters

from foodtech_ai_gateway import initialize_local_chat_registry as initialization
from foodtech_ai_gateway.registry import DynamoRegistry, RegistryConflict


NOW = datetime(2026, 11, 28, 15, 0, 0, tzinfo=timezone.utc)
ACCOUNT = "123456789012"
PERIOD = "2026-11"
MODEL_KEY = {"pk": "MODEL#llama3.1:8b", "sk": "META"}
PROVIDER_KEY = {"pk": "LIMIT#2026-11#PROVIDER#ollama", "sk": "META"}
PROJECT_KEY = {"pk": "LIMIT#2026-11#PROJECT#GLOBAL", "sk": "META"}
DIGEST = "sha256:" + "b" * 64
REFERENCE = "review-sha256:" + "c" * 64


class TransactionCanceled(Exception):
    pass


class LocalChatRegistryInitializationTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock(exceptions=SimpleNamespace(TransactionCanceledException=TransactionCanceled))
        self.registry = DynamoRegistry(initialization.TABLE, PERIOD, resource=Mock(), client=self.client)
        self.plan = initialization.ReviewedPlan(DIGEST, REFERENCE, NOW, Decimal("1.25"))
        self.client.transact_get_items.return_value = {"Responses": [{}, {}, {}]}

    def run_init(self, *, apply=False, plan=None):
        return initialization.initialize(self.registry, apply=apply, plan=plan, clock=lambda: NOW)

    def read_rows(self, *rows):
        self.client.transact_get_items.return_value = {
            "Responses": [{"Item": self.registry._av(row)} if row is not None else {} for row in rows],
        }

    def inserted(self):
        raw = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        decoder = initialization.TypeDeserializer()
        return [{name: decoder.deserialize(value) for name, value in action["Put"]["Item"].items()}
                for action in raw if "Put" in action]

    def test_default_only_reads_exact_fixed_snapshot(self):
        self.assertEqual(self.run_init(), "ALL_ABSENT")
        self.client.transact_write_items.assert_not_called()
        self.assertEqual(self.client.transact_get_items.call_args.kwargs["TransactItems"], [
            {"Get": {"TableName": initialization.TABLE, "Key": self.registry._av(key)}}
            for key in (MODEL_KEY, PROVIDER_KEY, PROJECT_KEY)
        ])

    def test_atomic_initialization_sets_known_model_and_zero_local_provider(self):
        self.assertEqual(self.run_init(apply=True, plan=self.plan), "INITIALIZED")
        self.client.transact_write_items.assert_called_once()
        model, provider, project = self.inserted()
        self.assertEqual({name: model[name] for name in ("model_id", "provider", "tier", "state", "local")},
                         {"model_id": "llama3.1:8b", "provider": "ollama", "tier": "TIER_3", "state": "ACTIVE", "local": True})
        self.assertEqual(model["model_manifest_digest"], DIGEST)
        self.assertEqual(model["approval_reference"], REFERENCE)
        self.assertIs(model["regression_passed"], True)
        self.assertEqual((provider["pk"], provider["remaining_usd"]), (PROVIDER_KEY["pk"], Decimal("0")))
        self.assertEqual((project["pk"], project["remaining_usd"]), (PROJECT_KEY["pk"], Decimal("1.25")))
        request = self.client.transact_write_items.call_args.kwargs
        operation = get_session().get_service_model("dynamodb").operation_model("TransactWriteItems")
        validate_parameters(request, operation.input_shape)
        self.assertTrue(all(action["Put"]["ConditionExpression"] == "attribute_not_exists(pk)"
                            for action in request["TransactItems"]))

    def test_month_pair_reuses_reviewed_model_and_never_refills_existing_balances(self):
        self.run_init(apply=True, plan=self.plan)
        model, provider, project = self.inserted()
        self.client.transact_write_items.reset_mock()
        self.read_rows(model, None, None)
        self.assertEqual(self.run_init(), "MONTH_ABSENT")
        self.assertEqual(self.run_init(apply=True, plan=self.plan), "INITIALIZED")
        operations = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual([next(iter(operation)) for operation in operations], ["ConditionCheck", "Put", "Put"])
        self.assertIn("#version = :version", operations[0]["ConditionCheck"]["ConditionExpression"])
        self.client.transact_write_items.reset_mock()
        self.read_rows(model, provider, {**project, "remaining_usd": Decimal("0.39"), "version": 4})
        self.assertEqual(self.run_init(apply=True, plan=self.plan), "PRESENT_UNCHANGED")
        self.client.transact_write_items.assert_not_called()

    def test_partial_or_incompatible_state_is_blocked(self):
        self.run_init(apply=True, plan=self.plan)
        model, provider, project = self.inserted()
        self.client.transact_write_items.reset_mock()
        for rows in ((model, None, project), (None, provider, project), (model, provider, None),
                     ({**model, "model_manifest_digest": "sha256:" + "a" * 64}, None, None),
                     (model, {**provider, "remaining_usd": Decimal("1")}, project)):
            with self.subTest(rows_present=tuple(row is not None for row in rows)), self.assertRaises(RegistryConflict):
                self.read_rows(*rows)
                self.run_init(apply=True, plan=self.plan)
        self.client.transact_write_items.assert_not_called()

    def test_condition_and_ambiguous_write_are_never_retried(self):
        for error, expected in ((TransactionCanceled(), RegistryConflict),
                                (ReadTimeoutError(endpoint_url="https://dynamodb.ap-southeast-2.amazonaws.com"),
                                 ReadTimeoutError)):
            with self.subTest(error=type(error)), self.assertRaises(expected):
                self.client.transact_write_items.reset_mock()
                self.client.transact_write_items.side_effect = error
                self.run_init(apply=True, plan=self.plan)
            self.client.transact_write_items.assert_called_once()

    def test_utc_rollover_is_checked_again_before_writing(self):
        clock = iter([NOW, NOW.replace(month=12)])
        with self.assertRaisesRegex(ValueError, "UTC month changed"):
            initialization.initialize(self.registry, apply=True, plan=self.plan, clock=lambda: next(clock))
        self.client.transact_write_items.assert_not_called()

    def test_explicit_apply_requires_review_before_connecting(self):
        with patch.object(initialization, "configured_registry") as connect:
            month = datetime.now(timezone.utc).strftime("%Y-%m")
            self.assertEqual(initialization.main(["--account-id", ACCOUNT, "--utc-month", month, "--apply"]), 2)
        connect.assert_not_called()

    def test_review_binds_account_entitlement_proof_and_decimal_allowance(self):
        reviewed = {
            "account_id": ACCOUNT, "region": initialization.REGION, "registry_table": initialization.TABLE,
            "utc_month": PERIOD, "model_id": "llama3.1:8b", "model_manifest_digest": DIGEST,
            "approval_reference": REFERENCE, "approved_at": "2026-11-28T15:00:00Z",
            "regression_passed": True, "usage_entitlement_confirmed": True,
            "project_accounting_allowance_usd": "1.25",
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "review.json"
            path.write_text(json.dumps(reviewed))
            def parse():
                return initialization.load_plan(path, account=ACCOUNT, period=PERIOD, now=NOW)

            self.assertEqual(parse(), self.plan)
            for changes in ({"usage_entitlement_confirmed": False}, {"regression_passed": 1}, {"model_manifest_digest": "wrong"},
                            {"account_id": "000000000000"}, {"utc_month": "2026-12"}, {"region": "us-east-1"},
                            {"approval_reference": "https://secret.example/?token=fixture"},
                            {"approved_at": "2026-11-28T15:00:01Z"}, {"project_accounting_allowance_usd": 1.25},
                            {"project_accounting_allowance_usd": "-1"}, {"extra": "value"}):
                path.write_text(json.dumps({**reviewed, **changes}))
                with self.subTest(changes=tuple(changes)), self.assertRaises(ValueError):
                    parse()
