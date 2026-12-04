import hashlib
import importlib.util
import json
import os
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urlparse

import httpx
from boto3.dynamodb.conditions import Key

from foodtech_business_api import ai, auth, cooking, serve_claim_business_api as claim, serve_customer_core_api as core
from foodtech_business_api.auth_store import CUSTOMER_AUTH_TABLE, DynamoAuthStore, LoginFlow, Session, get_customer_store
from foodtech_business_api.cooking_store import DynamoCookingStore, MemoryCookingStore
from foodtech_business_api.external_status_events import ExternalStatus
from foodtech_business_api.main import app as full_app
from foodtech_business_api.serve_tonkatsu_business_api import app as tonkatsu_app


ROOT = Path(__file__).resolve().parents[3]
EXECUTION = "509b8265-192c-4978-8464-2ca02fb56a4c"
SUBJECT = "e87e2fef-845f-4835-ac0b-d941ede66f08"
CLAIM_ROUTES = (
    ("POST", "/api/customer/ai/external/preview"),
    ("POST", f"/api/customer/ai/external/quotes/{EXECUTION}/confirm"),
    ("GET", f"/api/customer/ai/executions/{EXECUTION}/status"),
    ("GET", f"/api/customer/ai/executions/{EXECUTION}/events"),
)
SECURE_DEV = {
    "FOODTECH_STAGE": "dev",
    "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "true",
    "FOODTECH_AUTH_TABLE": "foodtech-auth-sessions-dev",
    "FOODTECH_COGNITO_ISSUER": "https://cognito-idp.ap-southeast-2.amazonaws.com/ap-southeast-2_FixtureId",
    "FOODTECH_COGNITO_DOMAIN": "https://login.example.test",
    "FOODTECH_CUSTOMER_CLIENT_ID": "customer-fixture",
    "FOODTECH_ADMIN_CLIENT_ID": "admin-fixture",
    "FOODTECH_CUSTOMER_CALLBACK": "https://customer.example.test/api/auth/customer/callback",
    "FOODTECH_ADMIN_CALLBACK": "https://admin.example.test/api/auth/admin/callback",
    "FOODTECH_CUSTOMER_WEB": "https://customer.example.test",
    "FOODTECH_ADMIN_WEB": "https://admin.example.test",
}


class CustomerCoreBusinessContainerTests(unittest.TestCase):
    def test_only_secure_reviewed_development_session_settings_start_container(self):
        with patch.object(core.uvicorn, "run") as run:
            for changes in (
                {"FOODTECH_STAGE": "production"},
                {"FOODTECH_AUTH_TABLE": ""},
                {"FOODTECH_AUTH_TABLE": "other-auth-sessions-dev"},
                {"FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "false"},
                {core.COOKING_STORE_SETTING: "wrong-cooking-table"},
                {core.COMBI_FILE_SETTING: "true"},
                {"FOODTECH_SECURE_COOKIES": "false"},
                {"FOODTECH_CUSTOMER_CALLBACK": "http://customer.example.test/callback"},
                {"FOODTECH_COGNITO_ISSUER": "https://identity.example.test/pool"},
            ):
                with self.subTest(changes=changes), patch.dict(os.environ, SECURE_DEV | changes, clear=True):
                    with self.assertRaises(SystemExit):
                        core.main()
            run.assert_not_called()
            with patch.dict(os.environ, SECURE_DEV, clear=True):
                core.main()
            run.assert_called_once_with(
                core.app, host="0.0.0.0", port=8080,
                proxy_headers=False, access_log=False,
            )

    def test_container_entrypoint_executes_core_module_without_tls_files(self):
        path = ROOT / "infra/containers/ai_service_entrypoint.py"
        spec = importlib.util.spec_from_file_location("service_entrypoint", path)
        entrypoint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entrypoint)
        with patch.dict(os.environ, {"FOODTECH_SERVICE": "customer-core-business-api"}, clear=True), \
                patch.object(entrypoint.tempfile, "mkdtemp") as make_directory, \
                patch.object(entrypoint.os, "execvpe") as execute:
            entrypoint.main()
            make_directory.assert_not_called()
            self.assertEqual(execute.call_args.args[1], ["python", "-m", "foodtech_business_api.serve_customer_core_api"])

    def test_container_materializes_only_the_opted_in_registration_tls_files(self):
        path = ROOT / "infra/containers/ai_service_entrypoint.py"
        spec = importlib.util.spec_from_file_location("service_entrypoint", path)
        entrypoint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entrypoint)
        names = (
            "FOODTECH_REGISTRATION_PINNED_SERVER_CERT",
            "FOODTECH_REGISTRATION_CORE_CLIENT_CERT",
            "FOODTECH_REGISTRATION_CORE_CLIENT_KEY",
        )
        material = "-----BEGIN TEST MATERIAL-----\n"
        env = {"FOODTECH_SERVICE": "customer-core-business-api", "FOODTECH_PRIVATE_REGISTRATION_ENABLED": "true",
               **{f"{name}_PEM": material for name in names}}
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, env, clear=True), \
             patch.object(entrypoint.tempfile, "mkdtemp", return_value=directory) as create_directory, \
             patch.object(entrypoint.os, "execvpe") as execute:
            entrypoint.main()
            create_directory.assert_called_once_with(prefix="foodtech-tls-", dir="/run/foodtech-tls")
            exported = execute.call_args.args[2]
            for name in names:
                self.assertNotIn(f"{name}_PEM", exported)
                target = Path(exported[name])
                self.assertEqual(target.read_text(), material)
                self.assertEqual(target.stat().st_mode & 0o777, 0o600)

    def test_identity_link_launcher_materializes_only_its_dedicated_tls_files(self):
        path = ROOT / "infra/containers/ai_service_entrypoint.py"
        spec = importlib.util.spec_from_file_location("identity_service_entrypoint", path)
        entrypoint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entrypoint)
        lanes = (
            ("customer-core-business-api", "FOODTECH_CUSTOMER_IDENTITY_LINK_", ("SERVER_CERT", "CLIENT_CERT", "CLIENT_KEY"),
             "foodtech_business_api.serve_customer_core_api"),
            ("identity-link", "FOODTECH_IDENTITY_LINK_", ("SERVER_CERT", "SERVER_KEY", "CLIENT_CA", "CLIENT_CERT"),
             "foodtech_business_api.serve_identity_link"),
        )
        for service, prefix, fields, module in lanes:
            with self.subTest(service=service), tempfile.TemporaryDirectory() as directory:
                env = {"FOODTECH_SERVICE": service, prefix + "ENABLED": "true",
                       **{prefix + name + "_PEM": "-----BEGIN TEST MATERIAL-----\n" for name in fields}}
                with patch.dict(os.environ, env, clear=True), \
                     patch.object(entrypoint.tempfile, "mkdtemp", return_value=directory), \
                     patch.object(entrypoint.os, "execvpe") as execute:
                    entrypoint.main()
                    self.assertEqual(execute.call_args.args[1], ["python", "-m", module])
                    exported = execute.call_args.args[2]
                    for name in fields:
                        self.assertNotIn(prefix + name + "_PEM", exported)
                        self.assertEqual(Path(exported[prefix + name]).stat().st_mode & 0o777, 0o600)

    def test_customer_refresh_uses_only_the_namespaced_session_key(self):
        resource = Mock()
        table = resource.Table.return_value
        table.update_item.return_value = {"Attributes": asdict(Session(
            "customer", SUBJECT, None, "csrf", 200, 0, refresh_ciphertext=b"cipher",
        ))}
        with patch("boto3.resource", return_value=resource):
            store = DynamoAuthStore(CUSTOMER_AUTH_TABLE, customer_namespace=True)
            lease = "synthetic-refresh-lease"
            for malformed in ("short", "A" * 44, "A" * 42 + "#"):
                with self.subTest(identifier=malformed):
                    self.assertIsNone(store.take_flow(malformed))
                    self.assertIsNone(store.read_session(malformed))
                    self.assertIsNone(store.take_session(malformed))
                    store.delete_session(malformed)
                    self.assertIsNone(store.claim_refresh(malformed, lease, 100, 130))
                    self.assertFalse(store.finish_refresh(malformed, lease, 0, 101, "access", b"replacement", 160))
            self.assertEqual(table.mock_calls, [])
            identifier = "a" * 40 + "_-A"
            self.assertIsNotNone(store.claim_refresh(identifier, lease, 100, 130))
            self.assertTrue(store.finish_refresh(identifier, lease, 0, 101, "access", b"replacement", 160))
        self.assertEqual([call.kwargs["Key"] for call in table.update_item.call_args_list],
                         [{"pk": f"CUSTOMER#SESSION#{identifier}"}] * 2)


class CustomerCoreSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_example_is_read_only_and_identical_for_distinct_customer_accounts(self):
        self.enterContext(patch.dict(os.environ, SECURE_DEV, clear=True))
        principals = {subject: {"epoch": 4} for subject in (SUBJECT, EXECUTION)}
        now = int(time.time())
        sessions = {
            "A" * 43: Session("customer", SUBJECT, "one@example.test", "csrf-a", now + 300, 4),
            "B" * 43: Session("customer", EXECUTION, "two@example.test", "csrf-b", now + 300, 4),
            "C" * 43: Session("admin", SUBJECT, None, "csrf-c", now + 300, 4),
        }
        authentication = Mock()
        authentication.read_session.side_effect = sessions.get
        authentication.principal_record.side_effect = principals.get
        self.enterContext(patch.object(core.business_app.state, "customer_auth_store", return_value=authentication))
        self.enterContext(patch.object(auth, "_checked_cognito_access", new_callable=AsyncMock, return_value=True))
        tenant_cooking = self.enterContext(patch.object(core, "get_cooking_store"))
        tenant_tiers = self.enterContext(patch.object(auth, "get_tier_store"))

        async def call_mock(function, *args, **kwargs):
            return function(*args, **kwargs)

        self.enterContext(patch.object(auth.asyncio, "to_thread", new=call_mock))
        path = "/api/customer/example"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                     base_url="https://customer.example.test") as client:
            self.assertEqual((await client.get(path)).status_code, 401)
            client.cookies.set(auth.SESSION_COOKIE, "C" * 43)
            self.assertEqual((await client.get(path)).status_code, 401)
            copies = []
            for token in ("A" * 43, "B" * 43):
                client.cookies.set(auth.SESSION_COOKIE, token)
                response = await client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers["cache-control"], "no-store")
                copies.append(response.content)
                self.assertEqual((await client.post(path, json={"observations": []})).status_code, 405)
            self.assertEqual(copies[0], copies[1])
            principals[EXECUTION]["epoch"] += 1
            self.assertEqual((await client.get(path)).status_code, 401)
            authentication.delete_session.assert_called_once_with("B" * 43)
        tenant_cooking.assert_not_called()
        tenant_tiers.assert_not_called()

        fixture = json.loads((ROOT / "fixtures/tonkatsu-process-high-v1.json").read_text(encoding="utf-8"))
        self.assertEqual(fixture["provenance"], "SYNTHETIC")
        self.assertEqual(json.loads(copies[0]), {
            "source": "SYNTHETIC", "readOnly": True, "title": "예시 조리 데이터",
            "message": "고객별 작업과 분리된 읽기 전용 시연 자료입니다.", "menu": "돈까스",
            "observations": [{"sequence": row["sequenceNumber"],
                              "elapsed_seconds": row["measurements"]["elapsedSeconds"],
                              "oil_temperature_c": row["measurements"]["temperatureCelsius"]} for row in fixture["records"]],
            "expected_process": {"status": fixture["expected"]["processStatus"],
                                 "temperature_status": fixture["expected"]["temperatureStatus"],
                                 "failure_sequence": fixture["expected"]["failureAtSequence"]},
        })

    async def test_chat_uses_customer_session_epoch_and_only_the_configured_chat_transport(self):
        session = Session("customer", SUBJECT, None, "csrf", int(time.time()) + 300, 7)
        chat = Mock(invoke=AsyncMock(return_value={"state": "SUCCEEDED"}))
        tier = Mock()
        tier.current.return_value = None
        self.enterContext(patch.object(auth, "get_tier_store", return_value=tier))
        messages = [{"role": "user", "content": "합성 질문"}]
        request = {"messages": messages}
        csrf = {"X-CSRF-Token": "csrf"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                     base_url="https://customer.example.test") as client, \
                httpx.AsyncClient(transport=httpx.ASGITransport(app=full_app),
                                  base_url="https://customer.example.test") as legacy:
            with patch.object(auth, "_session", new=AsyncMock(return_value=session)), \
                    patch.object(ai, "_session", new=AsyncMock(return_value=session)), \
                    patch.object(ai, "_invoke_local", new=AsyncMock(return_value={"state": "legacy"})) as old:
                me = await client.get("/api/customer/me")
                self.assertIs(me.json()["local_chat_enabled"], False)
                self.assertIs(me.json()["cooking_chat_enabled"], False)
                self.assertEqual((await client.post("/api/customer/ai/chat", json=request, headers=csrf)).status_code, 503)
                with patch.object(core.business_app.state, "customer_local_chat", chat):
                    self.assertIs((await client.get("/api/customer/me")).json()["local_chat_enabled"], True)
                    self.assertEqual((await client.post("/api/customer/ai/chat", json=request)).status_code, 403)
                    response = await client.post("/api/customer/ai/chat", json=request, headers=csrf)
                    self.assertEqual(response.json(), {"state": "SUCCEEDED"})
                    self.assertEqual(response.headers["cache-control"], "no-store")
                    chat.invoke.assert_awaited_once_with(subject=SUBJECT, epoch=7, messages=messages)
                    res = await client.post("/api/customer/ai/guidance", json={"prompt": "안내"}, headers=csrf)
                    self.assertEqual(res.status_code, 503)
                    res = await client.post("/api/customer/ai/cooking-chat",
                                            json={"job_id": EXECUTION, **request}, headers=csrf)
                    self.assertEqual(res.status_code, 503)
                old.assert_not_awaited()
                self.assertNotIn("local_chat_enabled", (await legacy.get("/api/customer/me")).json())
                self.assertEqual((await legacy.post("/api/customer/ai/chat", json=request, headers=csrf)).json(),
                                 {"state": "legacy"})

    async def test_combi_meal_listing_is_paginated_and_scoped_before_reopening(self):
        env = SECURE_DEV | {core.COOKING_STORE_SETTING: core.COOKING_TABLE, "FOODTECH_COOKING_TABLE": "legacy-table"}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        now = int(time.time())
        sessions = {token * 43: Session("customer", subject, None, "csrf", now + 300, 4)
                    for token, subject in (("A", SUBJECT), ("B", EXECUTION))}
        authentication = Mock()
        authentication.read_session.side_effect = sessions.get
        auth_states = {SUBJECT: {"epoch": 4}, EXECUTION: {"epoch": 4}}
        authentication.principal_record.side_effect = auth_states.get
        self.enterContext(patch.object(core.business_app.state, "customer_auth_store", return_value=authentication))
        self.enterContext(patch.object(auth, "_checked_cognito_access", new_callable=AsyncMock, return_value=True))

        async def call_mock(function, *args, **kwargs):
            return function(*args, **kwargs)

        self.enterContext(patch.object(auth.asyncio, "to_thread", new=call_mock))
        cooking_store = Mock(wraps=MemoryCookingStore())
        self.enterContext(patch.object(core, "get_cooking_store", return_value=cooking_store))
        path = "/api/customer/combi-meals"
        create = {"equipment_size": "MEDIUM_FIXED_RACK_10", "rack_count": 1, "pan_count": 10, "dry_rice_kg": "20",
                  "drained_rice_kg": "24", "added_water_kg": "20", "pan_tare_kg": "10", "rack_tare_kg": "0"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                     base_url="https://customer.example.test") as client:
            self.assertEqual((await client.get(path)).status_code, 401)
            client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
            self.assertEqual((await client.get(path)).status_code, 503)
            cooking_store.list_meal_refs.assert_not_called()
            os.environ[core.COMBI_FILE_SETTING] = "true"
            meal_ids = []
            for token in ("A", "A", "B"):
                client.cookies.set(auth.SESSION_COOKIE, token * 43)
                created = await client.post(path, headers={"X-CSRF-Token": "csrf"}, json=create)
                self.assertEqual(created.status_code, 201, created.text)
                meal_ids.append(created.json()["meal"]["meal_batch_id"])
            expected = sorted(meal_ids[:2])
            client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
            for limit in (0, 51):
                self.assertEqual((await client.get(path, params={"limit": limit})).status_code, 422)
            self.assertEqual((await client.get(path, params={"cursor": "MEAL#bad"})).status_code, 400)
            cooking_store.list_meal_refs.assert_not_called()
            first = await client.get(path, params={"limit": 1, "subject": EXECUTION})
            self.assertEqual(first.headers["cache-control"], "no-store")
            self.assertEqual(first.json(), {"items": [{"meal_batch_id": expected[0]}], "next_cursor": expected[0]})
            second = await client.get(path, params={"limit": 1, "cursor": first.json()["next_cursor"]})
            self.assertEqual(second.json(), {"items": [{"meal_batch_id": expected[1]}], "next_cursor": None})
            cooking_store.read_meal.assert_not_called()
            reopened = await client.get(f"{path}/{second.json()['items'][0]['meal_batch_id']}")
            self.assertEqual(reopened.json()["meal"]["meal_batch_id"], expected[1])
            self.assertEqual((await client.get(f"{path}/{meal_ids[2]}")).status_code, 404)
            client.cookies.set(auth.SESSION_COOKIE, "B" * 43)
            self.assertEqual((await client.get(path)).json()["items"], [{"meal_batch_id": meal_ids[2]}])
            auth_states[EXECUTION]["epoch"] += 1
            self.assertEqual((await client.get(path)).status_code, 401)

        with patch.object(cooking, "_session", new=AsyncMock(return_value=sessions["A" * 43])), \
                patch.object(cooking, "get_cooking_store", return_value=cooking_store):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=full_app),
                                         base_url="https://customer.example.test") as legacy:
                response = await legacy.get(path)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertEqual(response.json()["items"], [{"meal_batch_id": id} for id in expected])

    def test_dynamo_combi_meal_list_query_accesses_only_the_owner_ref_projection(self):
        client, database = Mock(), Mock()
        store = DynamoCookingStore(core.COOKING_TABLE, CUSTOMER_AUTH_TABLE,
                                   dynamodb_resource=database, dynamodb_client=client)
        table = database.Table.return_value
        partition = f"SCOPE#USER#{SUBJECT}#COMBI_MEALS"
        item_key = {"pk": partition, "sk": f"MEAL#{EXECUTION}"}
        table.query.return_value = {"Items": [{**item_key, "meal_batch_id": EXECUTION}], "LastEvaluatedKey": item_key}
        page = store.list_meal_refs(SUBJECT, 3, f"MEAL#{SUBJECT}")
        self.assertEqual(page, {"items": [{"meal_batch_id": EXECUTION}], "next_cursor": f"MEAL#{EXECUTION}"})
        table.query.assert_called_once_with(
            KeyConditionExpression=Key("pk").eq(partition) & Key("sk").begins_with("MEAL#"),
            ConsistentRead=True, Limit=3, Select="SPECIFIC_ATTRIBUTES", ProjectionExpression="pk, sk, meal_batch_id",
            ExclusiveStartKey={"pk": partition, "sk": f"MEAL#{SUBJECT}"},
        )
        table.scan.assert_not_called()

    async def test_combi_file_requires_opt_in_and_checks_the_authenticated_owner(self):
        env = SECURE_DEV | {core.COOKING_STORE_SETTING: core.COOKING_TABLE, "FOODTECH_DATA_TABLE": "unused"}
        self.enterContext(patch.dict(os.environ, env, clear=True))
        owners = {SUBJECT: {"epoch": 4}, EXECUTION: {"epoch": 4}}
        authentication = Mock()
        authentication.read_session.side_effect = lambda identifier: Session(
            "customer", SUBJECT if identifier == "A" * 43 else EXECUTION, None, "csrf", int(time.time()) + 300, 4,
        )
        authentication.principal_record.side_effect = owners.get
        self.enterContext(patch.object(core.business_app.state, "customer_auth_store", return_value=authentication))
        self.enterContext(patch.object(auth, "_checked_cognito_access", new_callable=AsyncMock, return_value=True))
        tier_store = Mock()
        tier_store.current.return_value = None
        self.enterContext(patch.object(auth, "get_tier_store", return_value=tier_store))
        async def call_mock(function, *args, **kwargs):
            return function(*args, **kwargs)

        self.enterContext(patch.object(auth.asyncio, "to_thread", new=call_mock))
        store = self.enterContext(patch.object(core, "get_cooking_store", return_value=MemoryCookingStore()))
        path = "/api/customer/combi-meals"
        create = {"equipment_size": "MEDIUM_FIXED_RACK_10", "rack_count": 1, "pan_count": 10, "dry_rice_kg": "20",
                  "drained_rice_kg": "24", "added_water_kg": "20", "pan_tare_kg": "10", "rack_tare_kg": "0"}
        prep_started = datetime.now(timezone.utc) - timedelta(minutes=40)
        preparation = {"expected_version": 1, "wash_count": 3, "soaking_water_celsius": "20",
                       "washed_rice_kg": "21", "soaked_rice_kg": "25", "soaking_started_at": prep_started.isoformat(),
                       "soaking_completed_at": (prep_started + timedelta(minutes=30)).isoformat(),
                       "draining_completed_at": (prep_started + timedelta(minutes=35)).isoformat()}
        arbitrary_preparation_path = f"{path}/{EXECUTION}/rice-preparation"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                     base_url="https://customer.example.test") as client:
            self.assertEqual((await client.get("/api/customer/me")).status_code, 401)
            self.assertEqual((await client.post(arbitrary_preparation_path, json=preparation)).status_code, 401)
            client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
            csrf = {"X-CSRF-Token": "csrf"}
            description = await client.get("/api/customer/me")
            self.assertEqual(description.status_code, 200, description.text)
            self.assertEqual(description.headers["cache-control"], "no-store")
            self.assertEqual(description.json()["combi_source_mode"], "DISABLED")
            self.assertEqual(description.json()["cooking_source_mode"], "PREBOUND")
            with patch.dict(os.environ, {core.COOKING_STORE_SETTING: ""}):
                disabled = await client.get("/api/customer/me")
                self.assertEqual(disabled.json()["cooking_source_mode"], "DISABLED")
                self.assertEqual((await client.get("/api/customer/cooking-jobs")).status_code, 503)
            self.assertEqual((await client.post(path, headers=csrf, json=create)).status_code, 503)
            self.assertEqual((await client.post(arbitrary_preparation_path, headers=csrf, json=preparation)).status_code, 503)
            store.assert_not_called()
            os.environ[core.COMBI_FILE_SETTING] = "true"
            description = await client.get("/api/customer/me")
            self.assertEqual(description.status_code, 200, description.text)
            self.assertEqual(description.headers["cache-control"], "no-store")
            self.assertEqual(description.json()["combi_source_mode"], "FILE_ONLY")
            self.assertEqual(description.json()["csrf"], "csrf")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=full_app),
                                         base_url="https://customer.example.test") as full:
                with patch.object(auth, "_session", new=AsyncMock(return_value=authentication.read_session("A" * 43))):
                    legacy = await full.get("/api/customer/me")
                    self.assertEqual(legacy.status_code, 200, legacy.text)
                    self.assertEqual(legacy.headers["cache-control"], "no-store")
                    self.assertNotIn("combi_source_mode", legacy.json())
                    self.assertNotIn("cooking_source_mode", legacy.json())
            response = await client.post(path, headers=csrf, json=create)
            self.assertEqual(response.status_code, 201, response.text)
            meal = response.json()["meal"]
            meal_id = meal["meal_batch_id"]
            meal_path = f"{path}/{meal_id}"
            prep_path = f"{meal_path}/rice-preparation"
            self.assertEqual((await client.post(prep_path, json=preparation)).status_code, 403)
            client.cookies.set(auth.SESSION_COOKIE, "B" * 43)
            self.assertEqual((await client.post(prep_path, headers=csrf, json=preparation)).status_code, 404)
            client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
            owners[SUBJECT] = {"epoch": 5}
            self.assertEqual((await client.post(prep_path, headers=csrf, json=preparation)).status_code, 401)
            owners[SUBJECT] = {"epoch": 4}
            recorded = await client.post(prep_path, headers=csrf, json=preparation)
            self.assertEqual(recorded.status_code, 201, recorded.text)
            data = recorded.json()
            self.assertEqual(data["meal"]["status"], "PREPARING_RICE")
            self.assertEqual(data["event"]["event"], "RICE_PREPARATION_RECORDED")
            self.assertEqual(data["event"]["actor"], SUBJECT)
            self.assertEqual((data["step"]["rice_preparation"]["soaking_seconds"],
                              data["step"]["rice_preparation"]["draining_seconds"]), ("1800", "300"))
            self.assertEqual((await client.post(prep_path, headers=csrf, json=preparation)).status_code, 409)
            updated_version = {**preparation, "expected_version": data["meal"]["version"]}
            self.assertEqual((await client.post(prep_path, headers=csrf, json=updated_version)).status_code, 422)
            revised = await client.post(prep_path, headers=csrf, json=updated_version | {
                "wash_count": 2, "reason": "기록 정정",
            })
            self.assertEqual(revised.status_code, 201, revised.text)
            self.assertEqual(revised.json()["event"]["previous"]["wash_count"], 3)
            current = (await client.get(meal_path)).json()
            self.assertEqual(current["rice"]["rice_preparation"]["wash_count"], 2)
            meal = current["meal"]
            file_path = f"{meal_path}/source-observations"
            window_path = f"{meal_path}/source-windows?phase=RICE"
            lines = []
            start = datetime(2026, 11, 20, tzinfo=timezone.utc)
            for sequence, (phase, step_key) in enumerate((
                ("RICE", "rice_cooking_job_id"), ("TRANSITION", "mode_transition_id"), ("MACKEREL", "mackerel_cooking_job_id"),
            ), 1):
                instant = (start + timedelta(seconds=sequence - 1)).isoformat()
                lines.append(json.dumps({
                    "eventId": f"{meal_id}-{sequence:06d}", "mealBatchId": meal_id, "cookingJobId": meal[step_key],
                    "deviceId": "combi-demo", "mockInstanceId": "mockprofile-120-a-001", "eventType": "OBSERVATION",
                    "occurredAt": instant, "receivedAt": instant, "sequence": sequence, "schemaVersion": "synthetic-combi-v1",
                    "programVersion": "demo-v1", "provenance": "SYNTHETIC", "dataQuality": "VALID", "phase": phase,
                    "phaseSecond": 1, "chamberCelsius": 100 if phase == "RICE" else 220, "climateSetpointPercent": 100,
                    "measuredHumidityPercent": None, "humidityValueSource": "NOT_SUPPORTED", "fanLevel": 4, "doorState": "CLOSED",
                }))
            payload = {"expected_version": meal["version"], "device_id": "combi-demo", "records": lines}
            self.assertEqual((await client.post(file_path, json=payload)).status_code, 403)
            client.cookies.set(auth.SESSION_COOKIE, "B" * 43)
            self.assertEqual((await client.get(meal_path)).status_code, 404)
            self.assertEqual((await client.post(file_path, headers=csrf, json=payload)).status_code, 404)
            client.cookies.set(auth.SESSION_COOKIE, "A" * 43)
            for changed in ({"provenance": "REAL"}, {"sequence": 2}, {"cookingJobId": EXECUTION}):
                invalid = [json.dumps(json.loads(lines[0]) | changed), *lines[1:]]
                self.assertEqual((await client.post(file_path, headers=csrf, json=payload | {"records": invalid})).status_code, 422)
            oversized = ["x" * 2049, *lines[1:]]
            self.assertEqual((await client.post(file_path, headers=csrf, json=payload | {"records": oversized})).status_code, 413)
            store.reset_mock()
            for principal in ({"epoch": 5}, {"epoch": 4, "deletion_lock_request": EXECUTION}):
                owners[SUBJECT] = principal
                self.assertEqual((await client.post(file_path, headers=csrf, json=payload)).status_code, 401)
            store.assert_not_called()
            owners[SUBJECT] = {"epoch": 4}
            imported = await client.post(file_path, headers=csrf, json=payload)
            self.assertEqual(imported.status_code, 201, imported.text)
            known_hash = hashlib.sha256(("\n".join(lines) + "\n").encode()).hexdigest()
            self.assertEqual(imported.json()["meal"]["source"]["raw_sha256"], known_hash)
            self.assertEqual((await client.get(meal_path)).json()["meal"]["source"]["phase_counts"],
                             {"RICE": 1, "TRANSITION": 1, "MACKEREL": 1})
            summary = await client.get(window_path)
            self.assertEqual(summary.status_code, 200, summary.text)
            self.assertEqual(summary.json()["raw_sha256"], known_hash)
            self.assertEqual(summary.json()["windows"][0]["sample_count"], 1)
            self.assertEqual((await client.post(file_path, headers=csrf, json=payload)).status_code, 409)
            for method, endpoint, body in (
                ("GET", file_path, None),
                ("POST", f"{meal_path}/source-live", {"expected_cursor": 0, "device_id": "combi-demo", "records": lines}),
                ("POST", f"{meal_path}/source-assessment/rice", {"expected_version": meal["version"]}),
                ("POST", f"{meal_path}/events", {"expected_version": meal["version"], "event": "RICE_STARTED",
                                                "observed_at": preparation["draining_completed_at"]}),
            ):
                with self.subTest(endpoint=endpoint):
                    self.assertEqual((await client.request(method, endpoint, headers=csrf, json=body)).status_code, 503)
            client.cookies.set(auth.SESSION_COOKIE, "B" * 43)
            self.assertEqual((await client.get(window_path)).status_code, 404)
            self.assertTrue(all(call.kwargs == {"table_name": core.COOKING_TABLE} for call in store.call_args_list))

    def test_combi_file_transaction_preserves_live_and_account_fences(self):
        client, database = Mock(), Mock()
        with patch.dict(os.environ, SECURE_DEV, clear=True):
            store = DynamoCookingStore(core.COOKING_TABLE, CUSTOMER_AUTH_TABLE,
                                       dynamodb_resource=database, dynamodb_client=client)
        database.Table.return_value.name = core.COOKING_TABLE
        meal = f"SCOPE#USER#{SUBJECT}#COMBI_MEAL#{EXECUTION}"
        refresh = f"SCOPE#USER#{SUBJECT}#COMBI_REFRESH#{EXECUTION}"
        store.attach_meal_source(meal, 1, {"sk": "META", "version": 2}, {"sk": "EVENT#02"},
                                 [{"sk": "RAW#0000"}], expected_epoch=4)
        transaction = client.transact_write_items.call_args.kwargs["TransactItems"]
        user_check = transaction[0]["ConditionCheck"]
        self.assertEqual(user_check["TableName"], CUSTOMER_AUTH_TABLE)
        self.assertEqual(user_check["Key"]["pk"], {"S": f"USER#{SUBJECT}"})
        self.assertIn("#epoch = :expected", user_check["ConditionExpression"])
        self.assertIn("attribute_not_exists(deletion_lock_request)", user_check["ConditionExpression"])
        self.assertEqual(user_check["ExpressionAttributeValues"][":expected"], {"N": "4"})
        live_check, legacy_check = [item["ConditionCheck"] for item in transaction[1:] if "ConditionCheck" in item]
        self.assertEqual(legacy_check["Key"], {"pk": {"S": meal}, "sk": {"S": "MEAL_AGGREGATE#DIRTY"}})
        self.assertEqual(legacy_check["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual(live_check["Key"], {"pk": {"S": f"{meal}#LIVE"}, "sk": {"S": "META"}})
        self.assertEqual(live_check["ConditionExpression"], "attribute_not_exists(pk)")
        self.assertEqual({item["Put"]["Item"]["pk"]["S"] for item in transaction if "Put" in item},
                         {meal, f"{meal}#SOURCE", refresh})
        self.assertEqual(transaction[-1]["Update"]["Key"]["pk"], {"S": f"SCOPE#USER#{SUBJECT}#COMBI_MEALS"})

        store.advance_meal(meal, 2, {"sk": "META", "version": 3}, {"sk": f"JOB#RICE#{EXECUTION}"},
                           {"sk": "EVENT#03"}, expected_epoch=4)
        preparation = client.transact_write_items.call_args.kwargs["TransactItems"]
        self.assertEqual([item["ConditionCheck"] for item in preparation if "ConditionCheck" in item], [user_check, legacy_check])
        self.assertEqual({item["Put"]["Item"]["pk"]["S"] for item in preparation if "Put" in item}, {meal, refresh})
        self.assertEqual(preparation[-1]["Update"]["Key"], transaction[-1]["Update"]["Key"])

    async def test_core_cooking_uses_only_opted_in_owned_storage(self):
        session = AsyncMock(return_value=Session("customer", SUBJECT, None, "csrf", int(time.time()) + 300, 0))
        route = "/api/customer/cooking-jobs"
        self.enterContext(patch.dict(os.environ, SECURE_DEV | {"FOODTECH_COOKING_TABLE": "legacy-table"}, clear=True))
        self.enterContext(patch.object(cooking, "_session", new=session))
        store = self.enterContext(patch.object(core, "get_cooking_store", return_value=MemoryCookingStore()))
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                     base_url="https://customer.example.test") as client:
            self.assertEqual((await client.get(route)).status_code, 503)
            store.assert_not_called()
            os.environ[core.COOKING_STORE_SETTING] = core.COOKING_TABLE
            self.assertEqual((await client.get(f"{route}/not-a-job")).status_code, 404)
            self.assertEqual((await client.get(f"{route}/{EXECUTION}/collection-evidence")).status_code, 503)
            self.assertEqual((await client.get(f"/api/customer/combi-meals/{EXECUTION}")).status_code, 503)
            store.assert_not_called()

            async def write(path, payload, status):
                response = await client.post(path, headers={"X-CSRF-Token": "csrf"}, json=payload)
                self.assertEqual(response.status_code, status, response.text)
                return response.json()

            job = await write(route, {"planned_portions": 2, "recipe_version": "recipe-v1", "thickness_cm": "1.20"}, 201)
            path = f"{route}/{job['job_id']}"
            lifted = datetime.now(timezone.utc) - timedelta(minutes=1)
            placed = lifted - timedelta(minutes=5)
            for event, times in [
                ("PREHEAT_COMPLETED", {}),
                ("COOKING_STARTED", {"actual_placed_at": placed.isoformat()}),
                ("COOKING_COMPLETED", {"actual_lifted_at": lifted.isoformat()}),
            ]:
                job = await write(path + "/transitions", {"expected_version": job["version"], "event": event, **times}, 200)
            probes = [{"item_id": item, "calibration_status": "OK",
                       "samples": [{"at_second": second, "celsius": "76"} for second in range(61)]}
                      for item in ["piece-1", "piece-2"]]
            job = await write(path + "/safety/core-check", {"expected_version": job["version"], "probes": probes}, 200)
            self.assertEqual(job["safety_status"], "PASSED")
            assessment = await write(path + "/assessments", {
                "expected_version": job["version"], "expected_current_version": 0, "kind": "INITIAL",
                "scores": dict.fromkeys(cooking.SCORE_ITEMS, 4), "observations": dict.fromkeys(cooking.SCORE_ITEMS, "합성 시험"),
                "scale_version": "tonkatsu-common-v1", "planned_portions": 2, "actual_portions": 2,
                "actual_mass_kg": "0.4", "load_percent": "50", "load_band": "PARTIAL",
            }, 201)
            snapshot = (await client.get(path)).json()
            self.assertEqual(snapshot["current_assessment"]["version"], assessment["version"])
            self.assertTrue(snapshot["current_assessment"]["usable"])
            self.assertEqual((await client.get(path + "/comparisons")).status_code, 200)
            self.assertTrue((await client.get(path + "/events")).json())
            self.assertEqual((await client.get(path + "/assessments")).json(), [assessment])
            recook = await write(path + "/recook", {
                "expected_version": snapshot["job"]["version"], "reason": "합성 재조리",
            }, 201)
            self.assertEqual(recook["source_job_id"], job["job_id"])
            self.assertNotEqual(recook["job_id"], job["job_id"])
            session.return_value = Session("customer", EXECUTION, None, "csrf", int(time.time()) + 300, 0)
            self.assertEqual((await client.get(path)).status_code, 404)
            self.assertTrue(store.call_args_list)
            self.assertTrue(all(call.kwargs == {"table_name": core.COOKING_TABLE} for call in store.call_args_list))

    async def test_core_preserves_customer_auth_and_isolates_claim_and_admin_routes(self):
        with patch.dict(os.environ, SECURE_DEV, clear=True), \
                patch.object(core.business_app.state, "customer_auth_store") as store:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                         base_url="https://customer.example.test") as client:
                self.assertEqual((await client.get("/healthz")).json(), {"status": "ok"})
                self.assertEqual((await client.get("/api/auth/customer/login")).status_code, 303)
                self.assertEqual((await client.get("/api/customer/me")).status_code, 401)
                self.assertEqual((await client.get("/api/customer/example")).status_code, 401)
                store.return_value.save_flow.assert_called_once()
                for method, path in (*CLAIM_ROUTES, ("POST", "/api/customer/ai/external/preview/"),
                                     ("GET", "/api/auth/admin/login"), ("GET", "/api/admin/me"),
                                     ("GET", "/api/internal/identity"), ("GET", "/openapi.json")):
                    with self.subTest(path=path):
                        response = await client.request(method, path, json={"model_id": "synthetic"})
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(response.headers["cache-control"], "no-store")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app, root_path="/api/customer"),
                                         base_url="https://customer.example.test") as mounted:
                self.assertEqual((await mounted.get("/api/customer/api/admin/me")).status_code, 404)
                self.assertEqual((await mounted.get("/api/customer" + CLAIM_ROUTES[2][1])).status_code, 404)

    async def test_core_login_session_is_shared_with_claim_without_legacy_fallback(self):
        rows = {f"USER#{SUBJECT}": {"epoch": 0}}
        resource = Mock()
        table = resource.Table.return_value
        table.put_item.side_effect = lambda Item, **kwargs: rows.update({Item["pk"]: Item}) or {}
        table.get_item.side_effect = lambda Key, **kwargs: {"Item": rows.get(Key["pk"])}
        table.delete_item.side_effect = lambda Key, **kwargs: {"Attributes": rows.pop(Key["pk"], None)}
        expires = int(time.time()) + 60
        status = AsyncMock(return_value=ExternalStatus(execution_id=EXECUTION, state="PENDING"))
        get_customer_store.cache_clear()
        self.addCleanup(get_customer_store.cache_clear)
        with patch.dict(os.environ, SECURE_DEV, clear=True), patch("boto3.resource", return_value=resource), \
                patch.object(auth, "_cognito_access", return_value=True), \
                patch.object(auth, "_exchange", new=AsyncMock(return_value={"id_token": "id", "access_token": "access"})), \
                patch.object(auth, "_claims", return_value={"sub": SUBJECT, "exp": expires}), \
                patch.object(ai, "_external_execution_status", new=status):
            legacy = DynamoAuthStore(CUSTOMER_AUTH_TABLE)
            legacy_customer_id = "c" * 42 + "A"
            legacy_admin_id = "a" * 42 + "A"
            legacy.save_session(legacy_customer_id, Session("customer", SUBJECT, None, "csrf", expires, 0))
            legacy.save_session(legacy_admin_id, Session("admin", SUBJECT, None, "csrf", expires, 0))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=core.app),
                                         base_url="https://customer.example.test") as customer, \
                    httpx.AsyncClient(transport=httpx.ASGITransport(app=claim.app),
                                      base_url="https://customer.example.test") as external:
                calls_before = len(table.mock_calls)
                malformed_session = {"Cookie": f"{auth.SESSION_COOKIE}=short"}
                response = await customer.get("/api/customer/me", headers=malformed_session)
                self.assertEqual(response.status_code, 401)
                response = await external.get(CLAIM_ROUTES[2][1], headers=malformed_session)
                self.assertEqual(response.status_code, 401)
                response = await customer.get("/api/auth/customer/callback",
                    params={"code": "synthetic", "state": "synthetic"}, headers={"Cookie": f"{auth.FLOW_COOKIE}=short"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(len(table.mock_calls), calls_before)

                response = await customer.get("/api/auth/customer/login")
                flow_id = customer.cookies[auth.FLOW_COOKIE]
                self.assertIn(f"CUSTOMER#FLOW#{flow_id}", rows)
                legacy.save_flow(flow_id, LoginFlow("admin", "state", "verifier", expires))
                state = parse_qs(urlparse(response.headers["location"]).query)["state"][0]
                response = await customer.get("/api/auth/customer/callback", params={"code": "synthetic", "state": state},
                    headers={"Cookie": f"{auth.FLOW_COOKIE}={flow_id}; {auth.SESSION_COOKIE}=short"})
                self.assertEqual(response.status_code, 303)
                table.delete_item.assert_called_once_with(Key={"pk": f"CUSTOMER#FLOW#{flow_id}"}, ReturnValues="ALL_OLD")
                self.assertNotIn(f"CUSTOMER#FLOW#{flow_id}", rows)
                self.assertEqual(rows[f"FLOW#{flow_id}"]["surface"], "admin")
                session_id = customer.cookies[auth.SESSION_COOKIE]
                self.assertIn(f"CUSTOMER#SESSION#{session_id}", rows)
                self.assertIsNone(legacy.read_session(session_id))
                for old in (legacy_customer_id, legacy_admin_id):
                    self.assertEqual((await external.get(CLAIM_ROUTES[2][1],
                        headers={"Cookie": f"{auth.SESSION_COOKIE}={old}"})).status_code, 401)
                    table.get_item.assert_called_with(Key={"pk": f"CUSTOMER#SESSION#{old}"}, ConsistentRead=True)
                response = await external.get(CLAIM_ROUTES[2][1],
                    headers={"Cookie": f"{auth.SESSION_COOKIE}={session_id}"})
                self.assertEqual((response.status_code, response.json()["state"]), (200, "PENDING"))
                status.assert_awaited_once_with(EXECUTION, SUBJECT)
                response = await customer.post("/api/customer/logout",
                    headers={"X-CSRF-Token": rows[f"CUSTOMER#SESSION#{session_id}"]["csrf"]})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn(f"CUSTOMER#SESSION#{session_id}", rows)
                self.assertIn(f"SESSION#{legacy_admin_id}", rows)
                self.assertIn(f"SESSION#{legacy_customer_id}", rows)

    async def test_existing_full_and_tonkatsu_surfaces_keep_claim_dispatch(self):
        for app in (full_app, tonkatsu_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://example.test") as client:
                self.assertEqual((await client.get(CLAIM_ROUTES[2][1])).status_code, 401)
