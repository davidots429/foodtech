import json
import os
import unittest
from contextlib import redirect_stdout
from io import StringIO
from unittest.mock import Mock, patch
from uuid import uuid4

from boto3.dynamodb.types import TypeSerializer

from foodtech_ai_gateway.registry import RegistryConflict
from foodtech_ai_gateway.withdrawal_reservation_worker import main, run_pass


class WithdrawalReservationWorkerTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.request = "synthetic-owner", str(uuid4())
        self.inventory = Mock(auth_table="auth", table_name="ai-registry")
        encode = TypeSerializer().serialize
        self.inventory._av.side_effect = lambda values: {name: encode(value) for name, value in values.items()}
        self.auth = {"pk": "USER#" + self.subject, "suspended": True, "deletion_lock_request": self.request}
        self.request_record = {"pk": "REGISTRY", "sk": "REQ#" + self.request, "status": "DELETING", "request_id": self.request}
        self.inventory.client.transact_get_items.side_effect = lambda **_: {
            "Responses": [{"Item": self.inventory._av(self.auth)}, {"Item": self.inventory._av(self.request_record)}]}
        self.inventory.active_execution_keys.return_value = {"keys": ["EXEC#one"], "next_cursor": None}
        self.rows = {"EXEC#one": self.eligible("EXEC#one")}
        def read(Key, **_):
            if Key == {"pk": "ACTIVE#" + self.subject, "sk": "EXEC#one"}:
                return {"Item": Key}
            return {"Item": self.rows.get(Key["pk"])}
        self.inventory.table.get_item.side_effect = read
        self.accounting = Mock(period="2026-10", table_name=self.inventory.table_name, auth_table=self.inventory.auth_table,
                               client=self.inventory.client)
        self.factory = Mock(return_value=self.accounting)
        self.scope = {"subject": self.subject, "request_id": self.request, "deletion_registry_table": "deletion-registry"}

    def eligible(self, key):
        return {"pk": key, "sk": "META", "tenant_id": self.subject, "state": "RESERVED",
                "external_dispatch_protocol": "MARKER_V1", "external_dispatch_period": "2026-10",
                "reserved_provider": "openai"}

    def run_worker(self, **bounds):
        return run_pass(inventory=self.inventory, registry_for=self.factory, **self.scope,
                        **({"page_size": 20, "max_pages": 20} | bounds))

    def test_recovers_only_never_authorized_calls_in_the_original_month(self):
        self.inventory.active_execution_keys.side_effect = [
            {"keys": ["EXEC#legacy", "EXEC#one"], "next_cursor": "EXEC#one"},
            {"keys": ["EXEC#sent"], "next_cursor": None},
        ]
        self.rows["EXEC#legacy"] = {name: value for name, value in self.eligible("EXEC#legacy").items()
                                    if name != "external_dispatch_protocol"}
        self.rows["EXEC#sent"] = self.eligible("EXEC#sent") | {"external_dispatch_authorized": True}
        self.assertEqual(self.run_worker(page_size=2), {"pages": 2, "reconciled": 1, "deferred": 2,
                                                       "finished_scan": True, "deletion_complete": False})
        self.factory.assert_called_once_with("2026-10")
        self.accounting.reconcile_unstarted_external.assert_called_once_with("one", **self.scope)
        self.assertEqual(self.inventory.active_execution_keys.call_args_list[1].kwargs["cursor"], "EXEC#one")
        self.assertEqual(self.inventory.client.transact_get_items.call_count, 2)

    def test_hold_blocks_inventory_before_reading_or_changing_execution(self):
        self.request_record["reconciliation_hold_until"] = 100
        with self.assertRaises(RegistryConflict):
            self.run_worker()
        self.inventory.active_execution_keys.assert_not_called()
        self.accounting.reconcile_unstarted_external.assert_not_called()

    def test_conflicting_reservation_is_deferred_without_retry_or_completion(self):
        self.accounting.reconcile_unstarted_external.side_effect = RegistryConflict("synthetic concurrent update")
        self.assertEqual(self.run_worker(), {"pages": 1, "reconciled": 0, "deferred": 1,
                                            "finished_scan": True, "deletion_complete": False})
        self.accounting.reconcile_unstarted_external.assert_called_once()

    def test_mismatched_owner_or_accounting_table_stops_without_mutation(self):
        self.rows["EXEC#one"]["tenant_id"] = "other-synthetic-owner"
        with self.assertRaises(RegistryConflict):
            self.run_worker()
        self.factory.assert_not_called()
        self.rows["EXEC#one"]["tenant_id"] = self.subject
        self.accounting.table_name = "other"
        with self.assertRaises(RegistryConflict):
            self.run_worker()
        self.accounting.reconcile_unstarted_external.assert_not_called()

    def test_repeated_cursor_and_page_budget_do_not_imply_completion(self):
        self.inventory.active_execution_keys.return_value = {"keys": ["EXEC#one"], "next_cursor": "EXEC#one"}
        self.assertFalse(self.run_worker(max_pages=1)["finished_scan"])
        self.accounting.reconcile_unstarted_external.reset_mock()
        with self.assertRaises(RegistryConflict):
            self.run_worker(max_pages=2)
        self.accounting.reconcile_unstarted_external.assert_called_once()

    def test_command_logs_only_counts(self):
        environment = {"FOODTECH_EXTERNAL_DISPATCH_RECOVERY_SUBJECT": self.subject,
                       "FOODTECH_EXTERNAL_DISPATCH_RECOVERY_REQUEST_ID": self.request,
                       "FOODTECH_EXTERNAL_DISPATCH_RECOVERY_EXECUTION_ID": "one",
                       "FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PERIOD": "2026-10",
                       "FOODTECH_EXTERNAL_DISPATCH_RECOVERY_PROVIDER": "openai"}
        output = StringIO()
        module = "foodtech_ai_gateway.withdrawal_reservation_worker"
        with (patch.dict(os.environ, environment, clear=True),
              patch(f"{module}.configured_worker", return_value=(self.inventory, self.factory, "deletion-registry")),
              redirect_stdout(output)):
            self.assertEqual(main(), 0)
        self.assertEqual(json.loads(output.getvalue()), {"pages": 1, "reconciled": 1, "deferred": 0,
                                                        "finished_scan": True, "deletion_complete": False,
                                                        "target_observed": True})
        for identifier in (self.subject, self.request, "EXEC#one"):
            self.assertNotIn(identifier, output.getvalue())

    def test_target_mode_ignores_other_markers_and_defers_accounting_mismatch(self):
        self.inventory.active_execution_keys.return_value = {"keys": ["EXEC#foreign", "EXEC#one"], "next_cursor": None}
        self.assertEqual(self.run_worker(target=("other", "2026-10", "openai"))["target_observed"], False)
        self.inventory.table.get_item.assert_called_once_with(
            Key={"pk": "ACTIVE#" + self.subject, "sk": "EXEC#other"}, ProjectionExpression="pk, sk", ConsistentRead=True)
        result = self.run_worker(target=("one", "2026-10", "google"))
        self.assertTrue(result["target_observed"])
        self.assertEqual(result["deferred"], 1)
        self.inventory.active_execution_keys.assert_not_called()
        self.accounting.reconcile_unstarted_external.assert_not_called()
