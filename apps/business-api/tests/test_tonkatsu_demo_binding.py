import contextlib
from copy import deepcopy
from decimal import Decimal
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from boto3.dynamodb.types import TypeSerializer

from foodtech_business_api import synthetic_demo_binding as shared
from foodtech_business_api import tonkatsu_demo_binding as binding
from foodtech_business_api.cooking_store import DynamoCookingStore


ROOT = Path(__file__).resolve().parents[3]
PLAN = binding.BindingPlan(
    "123456789012", "ba0a8400-3db1-40db-86a3-1eb50251c18b", "d70d0a3e-f0c4-42c1-a906-4c6a19af0844",
    "4032974e-031a-4e25-af84-c26dfe1c5df3", "2026-11-30T00:00:00Z", 3, 4,
)


class TonkatsuDemoBindingTests(unittest.TestCase):
    def setUp(self):
        self.client, self.data_table = Mock(), Mock()
        self.data_table.query.return_value = {"Count": 0}
        self.owner = {"pk": f"USER#{PLAN.subject}", "epoch": PLAN.expected_epoch}
        self.job = {
            "pk": PLAN.job_key, "sk": "META", "job_id": PLAN.job_id, "owner_subject": PLAN.subject,
            "menu": "TONKATSU", "provenance": "SYNTHETIC", "status": "READY", "version": PLAN.expected_version,
            "equipment_profile": "synthetic-fryer-approved-v2", "thickness_cm": "1.25",
            "thickness_profile": "STANDARD", "planned_portions": 4, "recipe_version": binding.RECIPE_VERSION,
            "tonkatsu_batch": deepcopy(binding.NORMAL_BATCH), "tonkatsu_batch_version": 1,
        }
        self.reverse = {"pk": PLAN.stream_key, "sk": "BINDING", "job_pk": PLAN.job_key, "job_id": PLAN.job_id}

    def set_read(self, job, reverse=None, **owner_changes):
        encode = TypeSerializer().serialize
        self.client.transact_get_items.return_value = {"Responses": [
            {"Item": {key: encode(value) for key, value in row.items()}} if row else {}
            for row in ({**self.owner, **owner_changes}, job, reverse)
        ]}

    def test_actual_binding_transaction_and_safe_replay(self):
        ddb = Mock()
        ddb.Table.return_value.name = shared.COOKING_TABLE
        store = DynamoCookingStore(shared.COOKING_TABLE, shared.CUSTOMER_AUTH_TABLE,
                                   dynamodb_resource=ddb, dynamodb_client=self.client)
        store.require_principal = True
        self.set_read(self.job)
        self.assertEqual(shared._bind(PLAN, self.client, self.data_table, store), "BOUND")
        owner, job, reverse, history, source = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(owner["ConditionCheck"]["Key"], {"pk": {"S": self.owner["pk"]}})
        self.assertEqual(owner["ConditionCheck"]["ExpressionAttributeValues"][":expected"], {"N": "4"})
        self.assertIn("attribute_not_exists(deletion_lock_request)", owner["ConditionCheck"]["ConditionExpression"])
        self.assertEqual(job["Put"]["ExpressionAttributeValues"][":expected"], {"N": "3"})
        self.assertEqual(job["Put"]["Item"]["version"], {"N": "4"})
        self.assertEqual(reverse["Update"]["Key"], {"pk": {"S": PLAN.stream_key}, "sk": {"S": "BINDING"}})
        self.assertEqual(reverse["Update"]["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual(history["Update"]["Key"]["sk"], {"S": "HISTORY#REVISION"})
        self.assertEqual(source, {"ConditionCheck": {"TableName": shared.DATA_TABLE,
            "Key": {"pk": {"S": PLAN.stream_key}, "sk": {"S": "SOURCE#REVISION"}},
            "ConditionExpression": "attribute_not_exists(pk)"}})

        bound = {**self.job, "source_binding": PLAN.source_binding, "version": PLAN.expected_version + 1}
        self.set_read(bound, self.reverse)
        self.assertEqual(shared._bind(PLAN, self.client, self.data_table, store), "ALREADY_BOUND")
        self.set_read(bound, self.reverse, epoch=5)
        with self.assertRaises(shared.BindingUnavailable):
            shared._bind(PLAN, self.client, self.data_table, store)
        self.set_read(bound, self.reverse)
        self.data_table.query.return_value = {"Count": 1}
        with self.assertRaises(shared.BindingUnavailable):
            shared._bind(PLAN, self.client, self.data_table, store)
        self.client.transact_write_items.assert_called_once()

    def test_nonmatching_profiles_and_business_state_are_rejected(self):
        store = Mock()
        for change in ({"equipment_profile": "synthetic-fryer"}, {"status": "RUNNING"}, {"planned_portions": 3},
                       {"recipe_version": "other"}, {"thickness_cm": "1.30"}, {"tonkatsu_batch_version": Decimal("1.5")},
                       {"tonkatsu_batch": {**binding.NORMAL_BATCH, "product_weights_g": [155] * 4}},
                       {"owner_subject": PLAN.run_id}, {"version": Decimal("3.5")}, {"provenance": "LIVE"}):
            with self.subTest(change=change):
                self.set_read({**self.job, **change})
                with self.assertRaises(shared.BindingUnavailable):
                    shared._bind(PLAN, self.client, self.data_table, store)
        store.bind_stream.assert_not_called()

    def test_preview_prepare_and_changed_output_never_contact_aws(self):
        argv = ["bind", "--account-id", PLAN.account_id, "--subject", PLAN.subject, "--job-id", PLAN.job_id,
                "--run-id", PLAN.run_id, "--start-at", PLAN.start_at, "--expected-version", "3",
                "--expected-epoch", "4"]

        def fake_generate(root, fixture, output):
            self.assertEqual(root, ROOT)
            self.assertEqual(fixture["fixtureId"], PLAN.fixture_id)
            self.assertEqual(fixture["logicalStartAt"], PLAN.start_at)
            with output.open("xb") as target:
                target.write(b"approved-native-bytes")

        with TemporaryDirectory() as temp, patch.object(Path, "cwd", return_value=ROOT), \
                patch.object(shared.boto3, "Session") as aws, patch.object(binding, "_generate", fake_generate):
            output = Path(temp) / "normal.json"
            with patch("sys.argv", argv), contextlib.redirect_stdout(io.StringIO()) as receipt:
                self.assertEqual(binding.main(), 0)
                self.assertEqual(json.loads(receipt.getvalue())["state"], "PREVIEW")
            with patch("sys.argv", argv + ["--prepare-output", str(output)]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(binding.main(), 0)
            with patch("sys.argv", argv + ["--apply", str(output)]), patch.object(binding, "_apply", return_value="BOUND") as apply, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(binding.main(), 0)
                apply.assert_called_once_with(PLAN)
            output.write_bytes(b"unreviewed-native-bytes")
            with patch("sys.argv", argv + ["--apply", str(output)]), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(binding.main(), 1)
            aws.assert_not_called()
