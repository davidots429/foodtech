import importlib.util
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

from foodtech_business_api import ai, auth, cooking, serve_claim_business_api as claim, serve_customer_core_api as core
from foodtech_business_api.auth_store import CUSTOMER_AUTH_TABLE, DynamoAuthStore, LoginFlow, Session, get_customer_store
from foodtech_business_api.cooking_store import MemoryCookingStore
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
                "foodtech_business_api.serve_customer_core_api:app", host="0.0.0.0", port=8080,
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
