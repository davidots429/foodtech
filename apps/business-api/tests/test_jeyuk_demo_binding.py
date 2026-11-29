import contextlib
from dataclasses import replace
from decimal import Decimal
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

from foodtech_business_api import jeyuk_demo_binding as binding
from foodtech_business_api.cooking_store import Conflict


ROOT = Path(__file__).resolve().parents[3]
PLAN = binding.BindingPlan(
    "123456789012", "ba0a8400-3db1-40db-86a3-1eb50251c18b", "d70d0a3e-f0c4-42c1-a906-4c6a19af0844",
    "4032974e-031a-4e25-af84-c26dfe1c5df3", "2026-11-30T00:00:00Z", 2, 4,
)


class JeyukDemoBindingTests(unittest.TestCase):
    def setUp(self):
        self.client, self.data_table, self.store = Mock(), Mock(), Mock()
        self.data_table.query.return_value = {"Count": 0}
        self.owner = {"pk": f"USER#{PLAN.subject}", "epoch": 4}
        self.job = {
            "pk": PLAN.job_key, "sk": "META", "job_id": PLAN.job_id, "owner_subject": PLAN.subject,
            "menu": "JEYUK", "provenance": "SYNTHETIC", "status": "READY", "version": 2,
            "equipment_profile": "jeyuk-small", "jeyuk_size_profile": "SMALL", "actual_load_kg": "1.8",
        }
        self.reverse = {"pk": PLAN.stream_key, "sk": "BINDING", "job_pk": PLAN.job_key, "job_id": PLAN.job_id}

    def set_read(self, owner, job, reverse=None):
        encode = TypeSerializer().serialize
        self.client.transact_get_items.return_value = {"Responses": [
            {"Item": {key: encode(value) for key, value in row.items()}} if row else {}
            for row in (owner, job, reverse)
        ]}

    def test_offline_preview_and_prepared_fixture_are_exact(self):
        arguments = [
            "bind", "--account-id", PLAN.account_id, "--subject", PLAN.subject, "--job-id", PLAN.job_id,
            "--run-id", PLAN.run_id, "--start-at", PLAN.start_at, "--expected-version", "2",
            "--expected-epoch", "4",
        ]
        with patch.object(binding.boto3, "Session") as aws, patch.object(Path, "cwd", return_value=ROOT):
            with patch("sys.argv", arguments), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(binding.main(), 0)
                self.assertEqual(json.loads(output.getvalue())["fixture_id"], PLAN.fixture_id)
                self.assertEqual(json.loads(output.getvalue())["state"], "PREVIEW")
            with TemporaryDirectory() as directory:
                candidate = Path(directory) / "prepared.json"
                exact = binding._checked_fixture(ROOT, PLAN)
                candidate.write_text(json.dumps(exact))
                binding._verify_prepared(candidate, exact)
                malformed = (
                    json.dumps(exact).replace('"seconds": 1,', '"seconds": true,', 1),
                    json.dumps(exact).replace('"seconds": 4,', '"seconds": 0, "seconds": 4,', 1),
                )
                for contents in malformed:
                    candidate.write_text(contents)
                    with patch("sys.argv", arguments + ["--apply", str(candidate)]), \
                            contextlib.redirect_stderr(io.StringIO()):
                        self.assertEqual(binding.main(), 1)
            aws.assert_not_called()

    def test_apply_has_verified_target_and_exact_atomic_guard(self):
        auth = binding.CUSTOMER_AUTH_TABLE
        cooking = binding.COOKING_TABLE
        data = binding.DATA_TABLE
        self.set_read(self.owner, self.job)
        session, sts, resource = Mock(), Mock(), Mock()
        sts.get_caller_identity.return_value = {
            "Account": PLAN.account_id, "Arn": f"arn:aws:sts::{PLAN.account_id}:assumed-role/dev/session",
        }
        session.client.side_effect = lambda name, **_: {"sts": sts, "dynamodb": self.client}[name]
        resource.Table.side_effect = {cooking: Mock(name="jobs"), data: self.data_table}.__getitem__
        resource.Table(cooking).name = cooking
        session.resource.return_value = resource

        def describe(TableName):
            keys = [{"AttributeName": "pk", "KeyType": "HASH"}]
            if TableName != auth:
                keys.append({"AttributeName": "sk", "KeyType": "RANGE"})
            return {"Table": {
                "TableArn": f"arn:aws:dynamodb:{binding.REGION}:{PLAN.account_id}:table/{TableName}",
                "TableStatus": "ACTIVE", "KeySchema": keys,
            }}

        self.client.describe_table.side_effect = describe
        with patch.object(binding.boto3, "Session", return_value=session) as constructor:
            self.assertEqual(binding._apply(PLAN), "BOUND")
        constructor.assert_called_once_with(profile_name="foodtech", region_name="ap-southeast-2")
        config = session.client.call_args.kwargs["config"]
        self.assertTrue(config.ignore_configured_endpoint_urls)
        self.assertEqual(config.account_id_endpoint_mode, "disabled")
        self.assertEqual(config.retries, {"total_max_attempts": 1})
        self.assertEqual([call.kwargs["TableName"] for call in self.client.describe_table.call_args_list], [
            auth, cooking, data,
        ])
        owner, forward, reverse, history, source = self.client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual(owner["ConditionCheck"]["TableName"], auth)
        self.assertEqual(owner["ConditionCheck"]["Key"], {"pk": {"S": self.owner["pk"]}})
        self.assertIn("#epoch = :expected", owner["ConditionCheck"]["ConditionExpression"])
        self.assertIn("attribute_not_exists(deletion_lock_request)", owner["ConditionCheck"]["ConditionExpression"])
        self.assertNotIn(":zero", owner["ConditionCheck"]["ExpressionAttributeValues"])
        self.assertEqual(owner["ConditionCheck"]["ExpressionAttributeValues"][":expected"], {"N": "4"})
        self.assertEqual(forward["Put"]["Item"]["pk"], {"S": PLAN.job_key})
        self.assertEqual(forward["Put"]["Item"]["version"], {"N": "3"})
        self.assertEqual(forward["Put"]["ExpressionAttributeValues"][":expected"], {"N": "2"})
        self.assertEqual(reverse["Update"]["Key"], {"pk": {"S": PLAN.stream_key}, "sk": {"S": "BINDING"}})
        self.assertEqual(reverse["Update"]["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual(history["Update"]["Key"], {
            "pk": {"S": f"SCOPE#USER#{PLAN.subject}#JOBS"}, "sk": {"S": "HISTORY#REVISION"},
        })
        self.assertEqual(source["ConditionCheck"], {
            "TableName": data,
            "Key": {"pk": {"S": PLAN.stream_key}, "sk": {"S": "SOURCE#REVISION"}},
            "ConditionExpression": "attribute_not_exists(pk)",
        })
        self.data_table.query.assert_called_once_with(
            KeyConditionExpression=Key("pk").eq(PLAN.stream_key), Limit=1, ConsistentRead=True, Select="COUNT",
        )

        self.set_read(self.owner, {**self.job, "version": 3, "source_binding": PLAN.source_binding}, self.reverse)
        with patch.object(binding.boto3, "Session", return_value=session):
            self.assertEqual(binding._apply(PLAN), "ALREADY_BOUND")
        self.client.transact_write_items.assert_called_once()

        class TransactionCanceled(ClientError):
            pass

        self.set_read(self.owner, self.job)
        self.client.exceptions.TransactionCanceledException = TransactionCanceled
        self.client.transact_write_items.reset_mock()
        self.client.transact_write_items.side_effect = TransactionCanceled({
            "Error": {"Code": "TransactionCanceledException"},
            "CancellationReasons": [{"Code": "None"}] * 4 + [{"Code": "ConditionalCheckFailed"}],
        }, "TransactWriteItems")
        with patch.object(binding.boto3, "Session", return_value=session), \
                self.assertRaisesRegex(binding.BindingUnavailable, "atomic bind conflicted"):
            binding._apply(PLAN)
        self.client.transact_write_items.assert_called_once()

        sts.get_caller_identity.return_value["Account"] = "999999999999"
        self.client.transact_get_items.reset_mock()
        with patch.object(binding.boto3, "Session", return_value=session), \
                self.assertRaisesRegex(binding.BindingUnavailable, "reviewed development account"):
            binding._apply(PLAN)
        self.client.transact_get_items.assert_not_called()

    def test_conflicts_and_activity_cannot_replay_or_write(self):
        cases = [
            ({"epoch": Decimal("4.1")}, {}, None),
            ({"epoch": True}, {}, None),
            ({"epoch": 5}, {"version": 3, "source_binding": PLAN.source_binding}, self.reverse),
            ({"deletion_lock_request": None}, {}, None),
            ({"suspended": True}, {}, None),
            ({}, {"owner_subject": PLAN.run_id}, None),
            ({}, {"provenance": "LIVE"}, None),
            ({}, {"version": Decimal("2.1")}, None),
            ({}, {"status": "COOKING"}, None),
            ({}, {"actual_load_kg": "2"}, None),
            ({}, {"version": 3, "source_binding": PLAN.source_binding}, {**self.reverse, "job_id": PLAN.run_id}),
            ({}, {}, self.reverse),
        ]
        for owner_changes, job_changes, reverse in cases:
            with self.subTest(owner=owner_changes, job=job_changes, reverse=reverse):
                self.set_read({**self.owner, **owner_changes}, {**self.job, **job_changes}, reverse)
                with self.assertRaises(binding.BindingUnavailable):
                    binding._bind(PLAN, self.client, self.data_table, self.store)
        self.set_read(self.owner, {**self.job, "version": 3, "source_binding": PLAN.source_binding}, self.reverse)
        self.data_table.query.return_value = {"Count": 1}
        with self.assertRaisesRegex(binding.BindingUnavailable, "already has collection data"):
            binding._bind(PLAN, self.client, self.data_table, self.store)
        self.store.bind_stream.assert_not_called()

        self.set_read(self.owner, self.job)
        self.data_table.query.return_value = {"Count": 0}
        self.store.bind_stream.side_effect = Conflict
        with self.assertRaisesRegex(binding.BindingUnavailable, "atomic bind conflicted"):
            binding._bind(PLAN, self.client, self.data_table, self.store)
        self.store.bind_stream.assert_called_once()

    def test_size_changes_fixture_identity_and_requires_matching_job(self):
        for size, load in (("medium", "12"), ("large", "60")):
            with self.subTest(size=size):
                plan = replace(PLAN, size=size)
                self.assertNotEqual(plan.fixture_id, PLAN.fixture_id)
                self.assertEqual(binding._checked_fixture(ROOT, plan)["actualLoadKg"], load)
                self.set_read(self.owner, self.job)
                with self.assertRaises(binding.BindingUnavailable):
                    binding._bind(plan, self.client, self.data_table, self.store)
                self.set_read(self.owner, {**self.job, "equipment_profile": f"jeyuk-{size}",
                                           "jeyuk_size_profile": size.upper(), "actual_load_kg": load})
                self.assertEqual(binding._bind(plan, self.client, self.data_table, self.store), "BOUND")
