"""Trial of customer Core projection using exact synthetic keys in existing DynamoDB tables."""

import argparse
import asyncio
from collections import Counter, defaultdict
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import secrets
import signal
import time
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import boto3
from boto3.dynamodb.conditions import Attr
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
import httpx

from foodtech_business_api import auth, cooking, serve_customer_core_api as core
from foodtech_business_api.auth_store import CUSTOMER_AUTH_TABLE, DynamoAuthStore, Session
from foodtech_business_api.cooking_store import DynamoCookingStore
from foodtech_collection_adapter.jeyuk_aws import DynamoJeyukIngestor
from foodtech_contracts.jeyuk_process import RULE_VERSION
from foodtech_standardization_worker.aws_flow import DynamoStandardizationWorker
from foodtech_standardization_worker.jeyuk_aws import DynamoJeyukProcessor
from foodtech_standardization_worker.jeyuk_job_bridge import DynamoJeyukJobBridge
from jeyuk_dynamodb_check import csharp_samples
from process_flow_dynamodb_check import ACCOUNT, COOKING_TABLE, DATA_TABLE, REGION


FIXTURE = Path(__file__).resolve().parents[2] / "fixtures/jeyuk-small-process-v1.json"
SAMPLES = 5
TRIAL_CALLS = 120
CLEANUP_CALLS = 75
PHASE_SECONDS = 60
CONFIG = Config(connect_timeout=2, read_timeout=2, retries={"total_max_attempts": 1},
                ignore_configured_endpoint_urls=True, account_id_endpoint_mode="disabled")


def key(table, pk, sk=None):
    return table, pk, sk


def item_key(pk, sk):
    return {"pk": pk} if sk is None else {"pk": pk, "sk": sk}


class Scope:
    """Check wire-level request destinations and retain synthetic write proofs in memory."""

    def __init__(self, keys, read_only, counter, owner, sessions, journal=None):
        self.keys = set(keys)
        self.read_only = set(read_only)
        self.counter = counter
        self.owner = owner
        self.sessions = set(sessions)
        self.puts = defaultdict(list)
        self.updates = set()
        self.counts = Counter()
        self.decode = TypeDeserializer().deserialize
        self.cleanup = False
        self.journal = journal
        self.deadline = time.monotonic() + PHASE_SECONDS

    def begin_cleanup(self):
        self.cleanup = True
        self.deadline = time.monotonic() + PHASE_SECONDS

    def check(self, model, params, **_):
        operation = model.name
        phase = "cleanup" if self.cleanup else "trial"
        self.counts[phase] += 1
        if (self.counts[phase] > (CLEANUP_CALLS if self.cleanup else TRIAL_CALLS)
                or time.monotonic() >= self.deadline):
            raise RuntimeError(f"{phase} request or time limit reached")
        if params["url"] != f"https://dynamodb.{REGION}.amazonaws.com/":
            raise RuntimeError("unexpected DynamoDB endpoint")
        if len(params["body"]) > 16_384:
            raise RuntimeError("unexpected DynamoDB request size")
        body = json.loads(params["body"])
        self.check_request(operation, body)
        if self.journal and not self.cleanup and operation in {"PutItem", "UpdateItem", "TransactWriteItems"}:
            append_journal(self.journal, [operation, body])

    def check_request(self, operation, body):
        if operation == "TransactWriteItems" and not self.cleanup:
            if not 1 <= len(body["TransactItems"]) <= 4:
                raise RuntimeError("unexpected DynamoDB transaction size")
            for item in body["TransactItems"]:
                action, member = next(iter(item.items()))
                self.check_item(action + "Item", member)
            return
        self.check_item(operation, body)

    def check_item(self, operation, body):
        allowed = {"GetItem", "DeleteItem"} if self.cleanup else {
            "GetItem", "PutItem", "UpdateItem", "ConditionCheckItem", "DeleteItem",
        }
        if operation not in allowed:
            raise RuntimeError("unexpected DynamoDB operation")
        identity = {name: self.decode(value) for name, value in body.get("Key", body.get("Item", {})).items()}
        selected = key(body["TableName"], identity.get("pk"), identity.get("sk"))
        if selected not in self.keys and (operation != "GetItem" or selected not in self.read_only):
            raise RuntimeError("DynamoDB request outside trial keys")
        if operation == "PutItem":
            self.puts[selected].append(identity)
        elif operation == "UpdateItem":
            if selected not in {self.counter, self.owner}:
                raise RuntimeError("unexpected DynamoDB update")
            self.updates.add(selected)
        elif operation == "DeleteItem":
            if not body.get("ConditionExpression") or (not self.cleanup and selected not in self.sessions):
                raise RuntimeError("deletion requires an owned trial record")

    def owns(self, selected, row, marker):
        if row in self.puts.get(selected, ()):
            return True
        if selected == self.counter and selected in self.updates and "revision" in row:
            return row == {**item_key(*selected[1:]), "revision": row["revision"]} and 1 <= row["revision"] <= SAMPLES
        return selected == self.owner and row.get("trial_id") == marker


class LocalFifo:
    def __init__(self):
        self.messages = []

    def send_message(self, *, MessageBody, **_):
        self.messages.append({"Body": MessageBody, "ReceiptHandle": str(len(self.messages))})

    def receive_message(self, **_):
        return {"Messages": self.messages[:1]}

    def delete_message(self, *, ReceiptHandle, **_):
        if self.messages.pop(0)["ReceiptHandle"] != ReceiptHandle:
            raise RuntimeError("unexpected synthetic receipt")


class TrialAuthStore(DynamoAuthStore):
    def __init__(self, table, marker):
        self.table = table
        self._namespace = "CUSTOMER#"
        self.marker = marker

    def delete_session(self, session_id):
        # The trial retains the real session reader and revocation trigger.
        # Refuse to delete a row that no longer belongs to the synthetic fixture.
        identity = self._key("SESSION", session_id)
        if identity is not None:
            self.table.delete_item(Key=identity, ConditionExpression=Attr("trial_id").eq(self.marker))


def cleanup(tables, selected_keys, scope, marker):
    scope.begin_cleanup()
    remaining = 0
    for selected in reversed(selected_keys):
        name, pk, sk = selected
        table, identity = tables[name], item_key(pk, sk)
        try:
            row = table.get_item(Key=identity, ConsistentRead=True).get("Item")
            if row is None:
                continue
            if not scope.owns(selected, row, marker):
                remaining += 1
                continue
            condition = Attr("pk").exists()
            for attribute, value in row.items():
                condition &= Attr(attribute).eq(value)
            table.delete_item(Key=identity, ConditionExpression=condition)
            remaining += int("Item" in table.get_item(Key=identity, ConsistentRead=True))
        except Exception:
            # Continue clearing independent owned keys. Never print record contents.
            remaining += 1
    print(json.dumps({"cleanup_remaining": remaining, "dynamodb_calls": dict(scope.counts)}), flush=True)
    if remaining:
        raise RuntimeError("cleanup could not prove all scoped keys absent")


def append_journal(journal, entry):
    journal.write(json.dumps(entry, separators=(",", ":")) + "\n")
    journal.flush()
    os.fsync(journal.fileno())


async def verify_projection(session, resource, tables, tokens, subjects, job_id, fixture, raws):
    owner, stranger = subjects
    data, jobs, accounts = (tables[name] for name in (DATA_TABLE, COOKING_TABLE, CUSTOMER_AUTH_TABLE))
    settings = {"FOODTECH_STAGE": "dev", "FOODTECH_AUTH_TABLE": CUSTOMER_AUTH_TABLE,
                "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "true", "FOODTECH_SECURE_COOKIES": "true",
                core.COOKING_STORE_SETTING: COOKING_TABLE}
    reader = TrialAuthStore(accounts, job_id)
    fifo = LocalFifo()
    ingestor = DynamoJeyukIngestor.__new__(DynamoJeyukIngestor)
    ingestor.table, ingestor.sqs, ingestor.queue_url = data, fifo, "synthetic-local-fifo"
    for raw in raws:
        ingestor.ingest(raw)
    worker = DynamoStandardizationWorker.__new__(DynamoStandardizationWorker)
    worker.sqs, worker.queue_url = fifo, ingestor.queue_url
    client = session.client("dynamodb", config=CONFIG)
    worker.jeyuk_processor = DynamoJeyukProcessor(data, client)
    with patch.dict(os.environ, settings):
        worker.jeyuk_job_bridge = DynamoJeyukJobBridge(jobs.name, aws_session=session, aws_config=CONFIG)
        store = DynamoCookingStore(jobs.name, accounts.name, dynamodb_resource=resource, dynamodb_client=client)

        async def permit_synthetic(_settings, subject, surface):
            return surface == "customer" and subject in subjects

        with patch.object(core.business_app.state, "customer_auth_store", return_value=reader), \
                patch.object(core, "get_cooking_store", return_value=store), \
                patch.object(auth.Settings, "from_env", return_value=object()), \
                patch.object(auth, "_checked_cognito_access", new=AsyncMock(side_effect=permit_synthetic)):
            path = f"/api/customer/cooking-jobs/{job_id}?process_view=AS_PROCESSED"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app), base_url="https://synthetic.invalid") as http:
                assert (await http.get(path)).status_code == 401
                for second in range(1, SAMPLES):
                    assert worker.run_once()[0]["second"] == second
                http.cookies.set(auth.SESSION_COOKIE, tokens[0])
                assert (await http.get(path)).json()["process_assessment_view"]["assessment"]["second"] == SAMPLES - 1
                identity = {"pk": f"USER#{owner}"}
                owned = Attr("trial_id").eq(job_id)
                accounts.update_item(Key=identity, ConditionExpression=owned,
                                     UpdateExpression="SET deletion_lock_request = :lock",
                                     ExpressionAttributeValues={":lock": job_id})
                try:
                    worker.run_once()
                except RuntimeError as error:
                    if "deletion-locked" not in str(error):
                        raise
                else:
                    raise AssertionError("worker accepted a deletion-locked synthetic principal")
                assert len(fifo.messages) == 1
                http.cookies.set(auth.SESSION_COOKIE, tokens[2])
                assert (await http.get(path)).status_code == 401
                assert "Item" not in jobs.get_item(Key=item_key(f"SCOPE#USER#{owner}#JOB#{job_id}", "EVENT#JEYUK#000005"),
                                                  ConsistentRead=True)
                current = jobs.get_item(Key=item_key(f"SCOPE#USER#{owner}#JOB#{job_id}", "META"), ConsistentRead=True)
                assert current["Item"]["process_assessment"]["second"] == SAMPLES - 1
                accounts.update_item(Key=identity, ConditionExpression=owned, UpdateExpression="REMOVE deletion_lock_request")
                result = worker.run_once()[0]
                assert result["replayed"] and result["job_result"] == "WARNING" and not fifo.messages
                http.cookies.set(auth.SESSION_COOKIE, tokens[0])
                visible = await http.get(path)
                assert visible.status_code == 200 and visible.headers["Cache-Control"] == "no-store"
                assert visible.json()["process_assessment_view"]["assessment"] == {
                    "second": SAMPLES, "status": "WARNING", "reason_codes": result["reason_codes"],
                    "rule_version": RULE_VERSION, "source_assessment_pk": f"JEYUK#{fixture}", "source_assessment_sk": "ASSESSMENT#000005",
                }
                assert "AGITATOR_JAM_WARNING" in result["reason_codes"]
                http.cookies.set(auth.SESSION_COOKIE, tokens[1])
                assert (await http.get(path)).status_code == 404
                http.cookies.set(auth.SESSION_COOKIE, tokens[0])
                accounts.update_item(Key=identity, ConditionExpression=owned,
                                     UpdateExpression="SET epoch = :epoch", ExpressionAttributeValues={":epoch": 5})
                assert (await http.get(path)).status_code == 401


def run(journal_path, *, cleanup_only=False):
    if os.getenv("AWS_PROFILE") != "foodtech":
        raise ValueError("AWS_PROFILE=foodtech is required")
    records = []
    if cleanup_only:
        with journal_path.open(encoding="utf-8") as journal:
            if journal_path.stat().st_mode & 0o077:
                raise ValueError("trial journal permissions must be private")
            records = [json.loads(line) for line in journal if line.endswith("\n")]
        job_id, owner, stranger, tokens = records.pop(0)
        if (any(str(UUID(identity, version=4)) != identity for identity in (job_id, owner, stranger))
                or len(tokens) != 3 or not all(re.fullmatch(r"[A-Za-z0-9_-]{43}", token) for token in tokens)):
            raise ValueError("invalid trial journal plan")
    else:
        job_id, owner, stranger = (str(uuid4()) for _ in range(3))
        tokens = [secrets.token_urlsafe(32) for _ in range(3)]
    fixture = f"jeyuk-core-trial-{job_id}"
    if not cleanup_only:
        raws = csharp_samples(fixture, FIXTURE, timeout=15)[:SAMPLES]
        if len(raws) != SAMPLES or any(len(raw.encode()) > 2048 for raw in raws):
            raise RuntimeError("invalid synthetic Jeyuk sample size")
    session = boto3.Session(profile_name="foodtech", region_name=REGION)
    sts = session.client("sts", config=CONFIG)
    if sts.meta.endpoint_url != f"https://sts.{REGION}.amazonaws.com":
        raise RuntimeError("unexpected STS endpoint")
    if sts.get_caller_identity()["Account"] != ACCOUNT:
        raise ValueError("unexpected AWS account")
    stream, job = f"JEYUK#{fixture}", f"SCOPE#USER#{owner}#JOB#{job_id}"
    counter = key(DATA_TABLE, stream, "SOURCE#REVISION")
    accounts = [key(CUSTOMER_AUTH_TABLE, f"USER#{subject}") for subject in (owner, stranger)]
    sessions = [key(CUSTOMER_AUTH_TABLE, f"CUSTOMER#SESSION#{token}") for token in tokens]
    selected_keys = [
        *accounts, *sessions, key(COOKING_TABLE, job, "META"), key(COOKING_TABLE, stream, "BINDING"),
        key(COOKING_TABLE, f"SCOPE#USER#{owner}#JOBS", "HISTORY#REVISION"),
        *(key(COOKING_TABLE, job, f"EVENT#JEYUK#{index:06d}") for index in range(1, SAMPLES + 1)),
        counter, key(DATA_TABLE, stream, "STATE"),
        *(key(DATA_TABLE, stream, f"{kind}#{index:06d}")
          for kind in ("RAW", "ASSESSMENT") for index in range(1, SAMPLES + 1)),
    ]
    stranger_job = f"SCOPE#USER#{stranger}#JOB#{job_id}"
    read_only = [key(COOKING_TABLE, job, "ASSESSMENT#CURRENT"),
                 key(COOKING_TABLE, stranger_job, "META"),
                 key(COOKING_TABLE, stranger_job, "ASSESSMENT#CURRENT")]
    scope = Scope(selected_keys, read_only, counter, accounts[0], sessions)
    session.events.register("before-call.dynamodb", scope.check)
    resource = session.resource("dynamodb", config=CONFIG)
    tables = {name: resource.Table(name) for name in (CUSTOMER_AUTH_TABLE, COOKING_TABLE, DATA_TABLE)}
    if cleanup_only:
        for operation, body in records:
            if operation not in {"PutItem", "UpdateItem", "TransactWriteItems"}:
                raise ValueError("unexpected trial journal entry")
            scope.check_request(operation, body)
        cleanup(tables, selected_keys, scope, job_id)
        journal_path.unlink()
        return
    for name, pk, sk in [*selected_keys, *read_only]:
        if "Item" in tables[name].get_item(Key=item_key(pk, sk), ConsistentRead=True):
            raise RuntimeError("trial key collision detected before writes")

    def seed(selected, record):
        name, pk, sk = selected
        tables[name].put_item(Item={**record, **item_key(pk, sk), "trial_id": job_id},
                              ConditionExpression=Attr("pk").not_exists())

    fd = os.open(journal_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as journal:
        append_journal(journal, [job_id, owner, stranger, tokens])
        scope.journal = journal
        try:
            for account in accounts:
                seed(account, {"epoch": 4})
            for subject, session_key in zip((owner, stranger, owner), sessions, strict=True):
                seed(session_key, asdict(Session("customer", subject, None, secrets.token_urlsafe(32), int(time.time()) + 180, 4)))
            proposal = cooking.NewJob(equipment_profile="jeyuk-small", actual_load_kg="1.8",
                                      planned_portions=2, recipe_version="synthetic-projection")
            meta = cooking.new_job_meta(owner, proposal, job_id=job_id)
            seed(key(COOKING_TABLE, job, "META"), {**meta, "status": "RUNNING", "source_binding": {
                "source_id": "synthetic-rest", "device_id": "mockprofile-110-a-001", "batch_id": fixture,
            }})
            seed(key(COOKING_TABLE, stream, "BINDING"), {"job_pk": job})
            asyncio.run(asyncio.wait_for(
                verify_projection(session, resource, tables, tokens, (owner, stranger), job_id, fixture, raws),
                timeout=PHASE_SECONDS,
            ))
        finally:
            cleanup(tables, selected_keys, scope, job_id)
    journal_path.unlink()
    print(json.dumps({"samples": SAMPLES, "owner_warning": True, "lock_replay": True, "scope": "local_core_real_dynamodb"}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--execute", type=Path, metavar="JOURNAL")
    mode.add_argument("--cleanup-only", type=Path, metavar="JOURNAL")
    options = parser.parse_args()
    if not (options.execute or options.cleanup_only):
        print(json.dumps({"execute": False, "samples": SAMPLES, "mutable_key_limit": 25, "read_only_key_limit": 3,
                          "trial_dynamodb_calls": TRIAL_CALLS, "cleanup_dynamodb_calls": CLEANUP_CALLS,
                          "phase_seconds": PHASE_SECONDS, "region": REGION}))
        return
    if not __debug__:
        raise RuntimeError("assertions are required for trial execution")

    def terminate(*_):
        raise InterruptedError("trial interrupted")

    signal.signal(signal.SIGTERM, terminate)
    run(options.execute or options.cleanup_only, cleanup_only=bool(options.cleanup_only))


if __name__ == "__main__":
    main()
