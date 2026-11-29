"""DynamoDB and FIFO contracts for the C# synthetic Jeyuk process stream."""

import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from boto3.dynamodb.types import TypeDeserializer

from foodtech_business_api import auth, cooking, serve_customer_core_api as core
from foodtech_business_api.auth_store import CUSTOMER_AUTH_TABLE, Session
from foodtech_business_api.cooking_store import DynamoCookingStore
from foodtech_business_api.jeyuk_source_evidence import audit_source_records
from foodtech_collection_adapter.jeyuk_aws import DynamoJeyukIngestor
from foodtech_standardization_worker.aws_flow import DynamoStandardizationWorker
from foodtech_standardization_worker.jeyuk_aws import DynamoJeyukProcessor
from foodtech_standardization_worker.jeyuk_job_bridge import DynamoJeyukJobBridge
from foodtech_contracts.jeyuk_process import RULE_VERSION, cooking_time_status


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures/jeyuk-small-process-v1.json"
SAFETY_FIXTURE = ROOT / "fixtures/jeyuk-small-safety-v1.json"
DLL = ROOT / "apps/mock-control/bin/Release/net10.0/MockControl.dll"


class ConditionalFailed(Exception):
    pass


class TransactionCanceled(Exception):
    pass


class FakeTable:
    name = "test-data"

    def __init__(self):
        self.items = {}
        self.exceptions = SimpleNamespace(ConditionalCheckFailedException=ConditionalFailed,
                                          TransactionCanceledException=TransactionCanceled)
        self.meta = SimpleNamespace(client=self)

    def transact_write_items(self, *, TransactItems):
        put, update = TransactItems[0]["Put"], TransactItems[1]["Update"]
        item = put["Item"]
        key = (item["pk"], item["sk"])
        if key in self.items:
            raise TransactionCanceled()
        revision = update["Key"]
        revision_key = (revision["pk"], revision["sk"])
        previous = self.items.get(revision_key, {}).get("revision", 0)
        self.items[key] = item
        self.items[revision_key] = {**revision, "revision": previous + 1}

    def get_item(self, *, Key, ConsistentRead):
        assert ConsistentRead
        item = self.items.get((Key["pk"], Key["sk"]))
        return {"Item": item} if item is not None else {}

    def put_item(self, *, Item, ConditionExpression):
        assert ConditionExpression is not None
        key = (Item["pk"], Item["sk"])
        if key in self.items:
            raise ConditionalFailed()
        self.items[key] = Item


class FakeSqs:
    def __init__(self):
        self.messages = []

    def send_message(self, **kwargs):
        self.messages.append(kwargs)


class FakeDdb:
    exceptions = SimpleNamespace(TransactionCanceledException=TransactionCanceled)

    def __init__(self, table):
        self.table = table
        self.decoder = TypeDeserializer()

    def transact_write_items(self, *, TransactItems):
        writes = []
        for operation in TransactItems:
            put = operation["Put"]
            item = {name: self.decoder.deserialize(value) for name, value in put["Item"].items()}
            key = (item["pk"], item["sk"])
            current = self.table.items.get(key)
            if put["ConditionExpression"] == "attribute_not_exists(pk)":
                allowed = current is None
            else:
                prior = self.decoder.deserialize(put["ExpressionAttributeValues"][":prior"])
                allowed = current is not None and current["last_second"] == prior and (
                    ":rule" not in put["ExpressionAttributeValues"] or
                    current.get("process_rule_version") == self.decoder.deserialize(put["ExpressionAttributeValues"][":rule"]))
            if not allowed:
                raise TransactionCanceled()
            writes.append((key, item))
        for key, item in writes:
            self.table.items[key] = item


@unittest.skipUnless(shutil.which("dotnet") and DLL.exists(), "built .NET 10 Mock required")
class JeyukAwsTests(unittest.TestCase):
    def test_sampled_overload_reaches_both_workers_and_versions_are_preserved(self):
        from copy import deepcopy
        from foodtech_standardization_worker.jeyuk_bridge import JeyukProcessStream
        with tempfile.TemporaryDirectory() as directory:
            fixture = json.loads(FIXTURE.read_text())
            fixture["samples"] = [{**fixture["samples"][0], "seconds": 2, "actualRpm": "30",
                                   "targetRpm": "30", "motorLoadPercent": "101"}]
            fixture.pop("checkpoints", None)
            source = Path(directory) / "overload.json"
            output = Path(directory) / "samples.jsonl"
            source.write_text(json.dumps(fixture))
            subprocess.run(["dotnet", str(DLL), "simulate-jeyuk", "--fixture", str(source),
                            "--output", str(output)], check=True, capture_output=True)
            raws = output.read_text().splitlines()
        table, sqs = FakeTable(), FakeSqs()
        ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
        ingestor.table, ingestor.sqs, ingestor.queue_url = table, sqs, "test.fifo"
        worker, local = DynamoJeyukProcessor(table, FakeDdb(table)), JeyukProcessStream()
        references = [ingestor.ingest(raw) for raw in raws]
        first = worker.process(references[0])
        self.assertEqual(local.accept(raws[0]).status, first["process_status"])
        self.assertEqual(first["process_status"], "FAILED")
        self.assertIn("MOTOR_OVERLOAD_TRIP", first["reason_codes"])
        self.assertNotIn("EMERGENCY_STOPPED", first["reason_codes"])
        self.assertEqual(first["process_rule_version"], RULE_VERSION)
        self.assertEqual(worker.process(references[1])["process_status"], "FAILED")
        self.assertTrue(worker.process(references[0])["replayed"])
        pk = references[0]["pk"]
        table.items[(pk, "ASSESSMENT#000001")].pop("process_rule_version")
        legacy = worker.process(references[0])
        self.assertEqual(legacy["process_rule_version"], "jeyuk-process-v1")
        table.items.pop((pk, "ASSESSMENT#000002"))
        table.items[(pk, "STATE")]["last_second"] = 1
        table.items[(pk, "STATE")].pop("process_rule_version")
        before = deepcopy(table.items)
        with self.assertRaisesRegex(ValueError, "rule changed"):
            worker.process(references[1])
        self.assertEqual(table.items, before)

    def test_full_medium_and_large_streams_persist_every_sample_and_safety_state(self):
        for size, seconds in (("medium", 900), ("large", 1500)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                output = Path(directory) / "samples.jsonl"
                fixture = ROOT / f"fixtures/jeyuk-{size}-full-v1.json"
                bound = Path(directory) / "bound.json"
                start = datetime(2026, 1, 1, tzinfo=timezone.utc)
                subprocess.run(["dotnet", str(DLL), "bind-jeyuk", "--fixture", str(fixture), "--output", str(bound),
                                "--fixture-id", f"jeyuk-{size}-full-v1", "--start-at", start.isoformat()],
                               check=True, capture_output=True)
                subprocess.run(["dotnet", str(DLL), "simulate-jeyuk", "--fixture", str(bound),
                                "--output", str(output)], check=True, capture_output=True)
                raws = output.read_text().splitlines()
                table, sqs = FakeTable(), FakeSqs()
                ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
                ingestor.table, ingestor.sqs, ingestor.queue_url = table, sqs, "test.fifo"
                worker = DynamoJeyukProcessor(table, FakeDdb(table))
                for raw in raws:
                    result = worker.process(ingestor.ingest(raw))
                self.assertEqual(len(raws), seconds)
                self.assertEqual((result["profile"], result["second"], result["process_status"],
                                  result["auto_safety_status"]), (size.upper(), seconds, "NORMAL", "PASSED"))
                self.assertEqual(len(sqs.messages), seconds)
                pk = f"JEYUK#jeyuk-{size}-full-v1"
                self.assertEqual(table.items[(pk, "STATE")]["last_second"], seconds)
                self.assertEqual(table.items[(pk, "SOURCE#REVISION")]["revision"], seconds)
                source = json.loads(fixture.read_text())
                identity = source["validationIdentity"]
                context = {"actual_load_kg": source["actualLoadKg"],
                    "ingredient_spec_id": identity["ingredientSpecId"], "ingredient_lot_id": identity["ingredientLotId"],
                    "supplier_id": identity["supplierId"], "sensor_id": identity["sensorId"],
                    "sensor_calibration_record_id": identity["sensorCalibrationRecordId"],
                    "process_condition_profile_id": identity["processConditionProfileId"],
                    "process_condition_version": identity["processConditionVersion"]}
                job = {"source_binding": {"batch_id": source["fixtureId"]}, "jeyuk_size_profile": size.upper(),
                    "equipment_profile": f"jeyuk-{size}", "validation_context": context,
                    "process_assessment": {"second": seconds, "source_assessment_sk": f"ASSESSMENT#{seconds:06d}",
                        "status": result["process_status"], "rule_version": RULE_VERSION},
                    "auto_safety_status": result["auto_safety_status"],
                    "mixture_hold_seconds": result["mixture_hold_seconds"],
                    "safety_passed_at_second": result["safety_passed_at_second"],
                    "actual_cooking_seconds": seconds, "process_time_status": cooking_time_status(size.upper(), seconds),
                    "actual_placed_at": start.isoformat(),
                    "actual_lifted_at": (start + timedelta(seconds=seconds)).isoformat(),
                    "process_assessment_status": result["process_status"]}
                assessments = [table.items[(pk, f"ASSESSMENT#{index:06d}")] for index in range(1, seconds + 1)]
                recorded_raw = [table.items[(pk, f"RAW#{index:06d}")] for index in range(1, seconds + 1)]
                checks = audit_source_records(job, assessments, recorded_raw)
                self.assertTrue(all(checks.values()))

    def test_safety_hold_is_persisted_with_process_state(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "safety.jsonl"
            subprocess.run(["dotnet", str(DLL), "simulate-jeyuk", "--fixture", str(SAFETY_FIXTURE),
                            "--output", str(output)], check=True, capture_output=True)
            raws = output.read_text().splitlines()
        table = FakeTable()
        sqs = FakeSqs()
        ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
        ingestor.table, ingestor.sqs, ingestor.queue_url = table, sqs, "test.fifo"
        worker = DynamoJeyukProcessor(table, FakeDdb(table))
        results = [worker.process(ingestor.ingest(raw)) for raw in raws]
        self.assertEqual((results[59]["auto_safety_status"], results[59]["mixture_hold_seconds"]),
                         ("PENDING", 59))
        self.assertEqual((results[60]["auto_safety_status"], results[60]["mixture_hold_seconds"],
                          results[60]["safety_passed_at_second"]), ("PASSED", 60, 61))
        state = table.items[("JEYUK#jeyuk-small-safety-v1", "STATE")]
        self.assertEqual(state["safety_state"]["passed_at_second"], 61)

    def test_raw_fifo_state_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "samples.jsonl"
            subprocess.run(["dotnet", str(DLL), "simulate-jeyuk", "--fixture", str(FIXTURE),
                            "--output", str(output)], check=True, capture_output=True)
            raws = output.read_text().splitlines()
        table = FakeTable()
        sqs = FakeSqs()
        ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
        ingestor.table = table
        ingestor.sqs = sqs
        ingestor.queue_url = "test.fifo"
        worker = DynamoJeyukProcessor(table, FakeDdb(table))

        for raw in raws:
            ingestor.ingest(raw)
        self.assertEqual(len(sqs.messages), 30)
        self.assertEqual(len({message["MessageDeduplicationId"] for message in sqs.messages}), 30)
        self.assertEqual({message["MessageGroupId"] for message in sqs.messages},
                         {"jeyuk-small-process-v1"})
        references = [json.loads(message["MessageBody"]) for message in sqs.messages]
        with self.assertRaisesRegex(ValueError, "out of order"):
            worker.process(references[1])
        results = [worker.process(reference) for reference in references]
        self.assertEqual(results[4]["process_status"], "WARNING")
        self.assertIn("AGITATOR_JAM_WARNING", results[4]["reason_codes"])
        self.assertEqual(results[29]["process_status"], "FAILED")
        self.assertIn("AGITATOR_FAILURE", results[29]["reason_codes"])
        self.assertEqual(table.items[("JEYUK#jeyuk-small-process-v1", "STATE")]["last_second"], 30)
        self.assertEqual(len([key for key in table.items if key[1].startswith("ASSESSMENT#")]), 30)
        self.assertTrue(worker.process(references[29])["replayed"])
        with self.assertRaisesRegex(ValueError, "changed"):
            ingestor.ingest(raws[0].replace('"actualRpm":20', '"actualRpm":21'))


@unittest.skipUnless(shutil.which("dotnet") and DLL.exists(), "built .NET 10 Mock required")
class JeyukCoreProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_worker_evidence_is_visible_only_to_the_active_job_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "jeyuk.jsonl"
            subprocess.run(["dotnet", str(DLL), "simulate-jeyuk", "--fixture", str(FIXTURE),
                            "--output", str(output)], check=True, capture_output=True, timeout=15)
            raws = output.read_text().splitlines()[:5]
        owner = "11319119-a61d-4eb2-935e-4ae50f995b31"
        stranger = "50b8d161-ef31-41f1-84f1-c00f177b894f"
        job_id = "f4137394-fa14-4ac6-a19d-11e15ec02edc"
        fixture = "jeyuk-small-process-v1"
        data, jobs, sqs = FakeTable(), FakeTable(), FakeSqs()
        jobs.name = core.COOKING_TABLE
        job_pk = f"SCOPE#USER#{owner}#JOB#{job_id}"
        history_pk = f"SCOPE#USER#{owner}#JOBS"
        source_pk = "JEYUK#" + fixture
        meta = cooking.new_job_meta(owner, cooking.NewJob(
            equipment_profile="jeyuk-small", actual_load_kg="1.8",
            planned_portions=2, recipe_version="synthetic-projection",
        ), job_id=job_id)
        # A trusted test fixture owns exactly one association. Core must not
        # expose its generic source-binding or source inspection paths.
        jobs.items[(source_pk, "BINDING")] = {"job_pk": job_pk}
        jobs.items[(job_pk, "META")] = {**meta, "status": "RUNNING", "source_binding": {
            "source_id": "synthetic-rest", "device_id": "mockprofile-110-a-001", "batch_id": fixture,
        }}
        accounts = {owner: {"epoch": 4}, stranger: {"epoch": 4}}
        decoder = TypeDeserializer()

        def commit_decision(*, TransactItems):
            checks = [op["ConditionCheck"] for op in TransactItems if "ConditionCheck" in op]
            self.assertEqual(len(checks), 1)
            guard = checks[0]
            self.assertEqual(guard["TableName"], CUSTOMER_AUTH_TABLE)
            self.assertEqual(guard["Key"], {"pk": {"S": f"USER#{owner}"}})
            self.assertIn("attribute_not_exists(deletion_lock_request)", guard["ConditionExpression"])
            self.assertIn("attribute_exists(pk) AND #epoch", guard["ConditionExpression"])
            updates = {}
            for operation in TransactItems:
                if "Put" not in operation:
                    continue
                write = operation["Put"]
                self.assertEqual(write["TableName"], core.COOKING_TABLE)
                row = {name: decoder.deserialize(value) for name, value in write["Item"].items()}
                self.assertIn(row["pk"], (job_pk, history_pk))
                updates[(row["pk"], row["sk"])] = row
            jobs.items.update(updates)

        resource = Mock()
        resource.Table.return_value = jobs
        ddb = Mock()
        ddb.transact_write_items.side_effect = commit_decision
        session = Mock()
        session.resource.return_value = resource
        session.client.return_value = ddb
        credential_store = Mock()
        credential_store.principal_record.side_effect = accounts.get
        credential_store.read_session.side_effect = lambda key: Session(
            "customer", owner if key == "A" * 43 else stranger, None, "csrf", int(time.time()) + 300, 4,
        )

        async def call_mock(function, *args, **kwargs):
            return function(*args, **kwargs)

        env = {"FOODTECH_AUTH_TABLE": CUSTOMER_AUTH_TABLE, "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "true",
               core.COOKING_STORE_SETTING: core.COOKING_TABLE}
        with patch.dict(os.environ, env, clear=True), \
                patch.object(core.business_app.state, "customer_auth_store", return_value=credential_store), \
                patch.object(auth.Settings, "from_env", return_value=Mock()), \
                patch.object(auth, "_checked_cognito_access", new=AsyncMock(return_value=True)), \
                patch.object(auth.asyncio, "to_thread", new=call_mock):
            reader = DynamoCookingStore(core.COOKING_TABLE, CUSTOMER_AUTH_TABLE,
                                        dynamodb_resource=resource, dynamodb_client=ddb)
            with patch.object(core, "get_cooking_store", return_value=reader) as storage:
                ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
                ingestor.table, ingestor.sqs, ingestor.queue_url = data, sqs, "test.fifo"
                for raw in raws:
                    ingestor.ingest(raw)
                worker = DynamoStandardizationWorker.__new__(DynamoStandardizationWorker)
                worker.queue_url = ingestor.queue_url
                worker.jeyuk_processor = DynamoJeyukProcessor(data, FakeDdb(data))
                worker.jeyuk_job_bridge = DynamoJeyukJobBridge(jobs.name, aws_session=session)
                messages = [{"Body": message["MessageBody"], "ReceiptHandle": str(i)}
                            for i, message in enumerate(sqs.messages)]
                worker.sqs = Mock()
                worker.sqs.receive_message.return_value = {"Messages": messages}
                processed = worker.run_once()
                self.assertEqual([result["job_result"] for result in processed],
                                 [result["process_status"] for result in processed])
                self.assertEqual(processed[-1]["job_result"], "WARNING")
                self.assertIn("AGITATOR_JAM_WARNING", processed[-1]["reason_codes"])
                self.assertEqual(worker.sqs.delete_message.call_count, 5)

                path = f"/api/customer/cooking-jobs/{job_id}"
                projection = path + "?process_view=AS_PROCESSED"
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                             base_url="https://customer.example.test") as client:
                    self.assertEqual((await client.get(projection)).status_code, 401)
                    storage.assert_not_called()
                    client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
                    response = await client.get(projection)
                    self.assertEqual(response.status_code, 200, response.text)
                    visible = response.json()["process_assessment_view"]
                    self.assertEqual((visible["view"], visible["status"]), ("AS_PROCESSED", "WARNING"))
                    self.assertEqual(visible["assessment"], {
                        "second": 5, "status": "WARNING", "reason_codes": processed[-1]["reason_codes"],
                        "rule_version": RULE_VERSION, "source_assessment_pk": source_pk,
                        "source_assessment_sk": "ASSESSMENT#000005",
                    })
                    self.assertNotIn("raw", visible["assessment"])
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    self.assertEqual(jobs.items[(job_pk, "EVENT#JEYUK#000005")]["to_status"], "WARNING")
                    storage.reset_mock()
                    self.assertEqual((await client.get(path + "/collection-evidence")).status_code, 503)
                    prohibited_binding = {"expected_version": 6, "source_id": "synthetic-rest",
                                          "device_id": "mockprofile-110-a-001", "batch_id": fixture}
                    self.assertEqual((await client.post(path + "/source-binding",
                        headers={"X-CSRF-Token": "csrf"}, json=prohibited_binding)).status_code, 503)
                    storage.assert_not_called()

                    client.cookies.set(auth.SESSION_COOKIE, "B" * 43)
                    self.assertEqual((await client.get(projection)).status_code, 404)
                    storage.reset_mock()
                    client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
                    for account in ({"epoch": 5}, {"epoch": 4, "deletion_lock_request": job_id}):
                        accounts[owner] = account
                        self.assertEqual((await client.get(projection)).status_code, 401)
                    storage.assert_not_called()


if __name__ == "__main__":
    unittest.main()
