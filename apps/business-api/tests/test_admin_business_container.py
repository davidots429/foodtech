import importlib.util
import os
from pathlib import Path
import time
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
from boto3.dynamodb.types import TypeDeserializer
from botocore.session import get_session
from botocore.validate import validate_parameters

from foodtech_ai_gateway.policy import _active
from foodtech_ai_gateway.registry import DynamoRegistry
from foodtech_business_api import auth, serve_admin_business_api as admin, tier
from foodtech_business_api.admin_model_trial import AUTH_TABLE, REGISTRY_TABLE, TRIAL_ROUTE, DynamoModelTrialStore
from foodtech_business_api.auth_store import DynamoAuthStore, LoginFlow, MemoryStore, Session
from foodtech_business_api.tier_store import MemoryTierStore

ENV = {
    "FOODTECH_STAGE": "dev",
    "FOODTECH_ENVIRONMENT": "dev",
    "FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "true",
    "FOODTECH_AUTH_TABLE": "foodtech-auth-sessions-dev",
    "FOODTECH_TIER_TABLE": "foodtech-tier-requests-dev",
    "FOODTECH_AUTH_REFRESH_KEY_ARN": "arn:aws:kms:ap-southeast-2:123456789012:key/12345678-1234-1234-1234-123456789012",
    "FOODTECH_COGNITO_ISSUER": "https://cognito-idp.ap-southeast-2.amazonaws.com/ap-southeast-2_Fixture",
    "FOODTECH_COGNITO_DOMAIN": "https://login.example.test",
    "FOODTECH_CUSTOMER_CLIENT_ID": "customer123",
    "FOODTECH_ADMIN_CLIENT_ID": "admin123",
    "FOODTECH_ADMIN_WEB": "https://admin.example.test",
}
class AdminContainerTests(unittest.TestCase):
    def test_startup_uses_only_secure_admin_configuration(self):
        broken = [
            {"FOODTECH_STAGE": "prod"},
            {"FOODTECH_SECURE_COOKIES": "false"},
            {"FOODTECH_CUSTOMER_CLIENT_ID": "admin123"},
            {"FOODTECH_CUSTOMER_CLIENT_ID": ""},
            {"FOODTECH_COGNITO_ISSUER": "https://login.example.test/pool"},
            {"FOODTECH_COGNITO_DOMAIN": "https://login.example.test/path"},
            {"FOODTECH_ADMIN_WEB": "https://guest@admin.example.test"},
            {"FOODTECH_AUTH_TABLE": ""},
            {"FOODTECH_TIER_TABLE": "wrong-dev"},
            {"FOODTECH_AUTH_REFRESH_KEY_ARN": ""},
            {"FOODTECH_PRINCIPAL_PROVISIONING_ENABLED": "false"},
        ]
        with patch.object(admin.uvicorn, "run") as run:
            for changes in broken:
                with (self.subTest(changes=changes), patch.dict(os.environ, ENV | changes, clear=True),
                      self.assertRaises(SystemExit)):
                    admin.main()
            run.assert_not_called()
            with patch.dict(os.environ, ENV, clear=True):
                admin.main()
            run.assert_called_once_with(admin.app, host="0.0.0.0", port=8080, ws="none",
                                        proxy_headers=False, access_log=False)

    def test_model_trial_startup_only_enables_exact_opt_in_tables(self):
        opt_in = {"FOODTECH_ADMIN_MODEL_TRIAL_ENABLED": "true", "FOODTECH_AI_REGISTRY_TABLE": REGISTRY_TABLE}
        with (patch.object(admin.uvicorn, "run") as run,
              patch.object(admin.app.state, "admin_model_trial_store", None),
              patch("foodtech_business_api.admin_model_trial.boto3.client") as client):
            with patch.dict(os.environ, ENV | (opt_in | {"FOODTECH_ADMIN_MODEL_TRIAL_ENABLED": "false"}), clear=True):
                admin.main()
            self.assertIsNone(admin.app.state.admin_model_trial_store)
            client.assert_not_called()
            with (patch.dict(os.environ, ENV | opt_in | {"FOODTECH_AI_REGISTRY_TABLE": "arbitrary"}, clear=True),
                  self.assertRaises(SystemExit)):
                admin.main()
            run.assert_called_once()
            with patch.dict(os.environ, ENV | opt_in, clear=True):
                admin.main()
            self.assertIsInstance(admin.app.state.admin_model_trial_store, DynamoModelTrialStore)
            self.assertEqual(client.call_args.args, ("dynamodb",))
            self.assertEqual(client.call_args.kwargs["region_name"], "ap-southeast-2")

    def test_entrypoint_selects_admin_launcher(self):
        path = Path(__file__).resolve().parents[3] / "infra/containers/ai_service_entrypoint.py"
        spec = importlib.util.spec_from_file_location("service_entrypoint", path)
        entrypoint = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entrypoint)
        with (patch.dict(os.environ, {"FOODTECH_SERVICE": "admin-business-api"}, clear=True),
              patch.object(entrypoint.os, "execvpe") as execvpe,
              patch.object(entrypoint.tempfile, "mkdtemp") as make_directory):
            entrypoint.main()
        self.assertEqual(execvpe.call_args.args[1], ["python", "-m", "foodtech_business_api.serve_admin_business_api"])
        make_directory.assert_not_called()

    def test_admin_flow_and_session_keys_cannot_alias_customer_or_legacy(self):
        with patch("boto3.resource"):
            isolated = DynamoAuthStore("table", admin_namespace=True)
        isolated.table = Mock()
        isolated.table.get_item.return_value = {}
        isolated.table.delete_item.return_value = {}
        token = "a" * 43
        self.assertIsNone(isolated.take_flow(token))
        self.assertIsNone(isolated.read_session(token))
        isolated.delete_session(token)
        reads = [call.kwargs["Key"]["pk"] for call in isolated.table.method_calls]
        self.assertEqual(reads, [f"ADMIN#FLOW#{token}", f"ADMIN#SESSION#{token}", f"ADMIN#SESSION#{token}"])
        isolated.table.reset_mock()
        isolated.delete_session(f"CUSTOMER#SESSION#{token}")
        self.assertIsNone(isolated.take_flow(f"FLOW#{token}"))
        isolated.table.assert_not_called()
        self.assertEqual(isolated.table.method_calls, [])
        with self.assertRaises(ValueError):
            isolated.save_flow(token, LoginFlow("customer", "state", "verifier", 1))
        with self.assertRaises(ValueError):
            isolated.save_session(token, Session("customer", "subject", None, "csrf", 1, 0))


    def test_only_admin_store_projects_principal_fields(self):
        for private in (True, False):
            with self.subTest(private=private), patch("boto3.resource"):
                store = DynamoAuthStore("table", admin_namespace=private)
                store.table.get_item.return_value = {"Item": {"pk": "USER#fixture", "epoch": 0}}
                self.assertEqual(store.principal_record("fixture")["epoch"], 0)
                arguments = {"Key": {"pk": "USER#fixture"}, "ConsistentRead": True}
                if private:
                    arguments.update(
                        ProjectionExpression="pk, #epoch, suspended, deletion_lock_request, admin_blocked",
                        ExpressionAttributeNames={"#epoch": "epoch"},
                    )
                store.table.get_item.assert_called_once_with(**arguments)


class AdminBoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = MemoryStore()
        self.store.principals["demo-admin"] = {"epoch": 0, "suspended": False}
        self.enterContext(patch.dict(os.environ, ENV, clear=True))
        self.enterContext(patch.object(admin.app.state, "admin_auth_store", return_value=self.store))
        self.enterContext(patch.object(auth, "_cognito_access", return_value=True))

        async def run_in_memory(function, *args, **kwargs):
            return function(*args, **kwargs)

        self.enterContext(patch("asyncio.to_thread", side_effect=run_in_memory))
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=admin.app), base_url=ENV["FOODTECH_ADMIN_WEB"],
        ))

    async def test_minimum_admin_surface_only(self):
        self.assertEqual((await self.client.get("/healthz")).status_code, 200)
        paths = [
            ("GET", "/api/auth/customer/signup"), ("GET", "/api/auth/admin/login"),
            ("GET", "/api/auth/admin/callback"), ("GET", "/api/customer/me"),
            ("POST", "/api/admin/users/demo-admin/suspend"),
            ("POST", "/api/admin/users/demo-admin/revoke-admin"),
            ("GET", "/api/auth/admin/password"), ("GET", "/api/admin/tier-requests/pending/"),
            ("GET", "/api/internal/jobs"), ("GET", "/docs"), ("POST", TRIAL_ROUTE),
        ]
        for method, path in paths:
            with self.subTest(method=method, path=path):
                self.assertEqual((await self.client.request(method, path)).status_code, 404)
        self.assertEqual((await self.client.get("/api/admin/me")).status_code, 401)
        self.store.save_session("customer-cookie", Session("customer", "demo-admin", None, "csrf", int(time.time()) + 60, 0))
        self.client.cookies.set(auth.SESSION_COOKIE, "customer-cookie")
        self.assertEqual((await self.client.get("/api/admin/me")).status_code, 401)
        self.assertIn("customer-cookie", self.store.sessions)

    async def test_model_trial_uses_only_admin_session_and_atomic_review_registration(self):
        client = get_session().create_client("dynamodb", region_name="ap-southeast-2",
                                             aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        trial_store = DynamoModelTrialStore(client)
        body = {"provider": "google", "provider_model_id": "synthetic/custom-v1", "artifact_sha256": "a" * 64,
                "requested_tier": "TIER_2"}
        headers = {"X-CSRF-Token": "trial-csrf", "Idempotency-Key": str(uuid4())}
        session = Session("admin", "demo-admin", None, "trial-csrf", int(time.time()) + 600, 7)
        self.store.principals[session.subject]["epoch"] = session.epoch
        self.store.save_session("admin-trial", session)
        with (patch.object(admin.app.state, "admin_model_trial_store", trial_store),
              patch.object(client, "transact_write_items") as transaction):
            self.assertEqual((await self.client.post(TRIAL_ROUTE, headers=headers, json=body)).status_code, 401)
            self.store.save_session("customer-trial", Session(
                "customer", session.subject, None, session.csrf, session.expires, session.epoch))
            self.client.cookies.set(auth.SESSION_COOKIE, "customer-trial")
            self.assertEqual((await self.client.post(TRIAL_ROUTE, headers=headers, json=body)).status_code, 401)
            self.client.cookies.set(auth.SESSION_COOKIE, "admin-trial")
            self.assertTrue((await self.client.get("/api/admin/me")).json()["model_trial_enabled"])
            self.assertEqual((await self.client.post(TRIAL_ROUTE, headers={"Idempotency-Key": headers["Idempotency-Key"]},
                                                     json=body)).status_code, 403)
            self.assertEqual((await self.client.post(TRIAL_ROUTE, headers={"X-CSRF-Token": "trial-csrf"},
                                                     json=body)).status_code, 422)
            for path in (TRIAL_ROUTE + "/", TRIAL_ROUTE + "?x=1", TRIAL_ROUTE.replace("trial", "%74rial"),
                         TRIAL_ROUTE.replace("trial", "regression"), TRIAL_ROUTE.replace("trial", "approval"),
                         TRIAL_ROUTE.replace("trial", "activate")):
                self.assertEqual((await self.client.post(path, headers=headers, json=body)).status_code, 404)
            self.assertEqual((await self.client.get(TRIAL_ROUTE)).status_code, 404)
            rejected = await self.client.post(TRIAL_ROUTE, headers=headers, json=body | {"approved_by": "forged"})
            self.assertEqual(rejected.status_code, 422)
            self.assertNotIn("forged", rejected.text)
            rejected = await self.client.post(TRIAL_ROUTE, headers=headers,
                                              json=body | {"provider_model_id": "https://example.test/model"})
            self.assertEqual(rejected.status_code, 422)
            transaction.assert_not_called()

            response = await self.client.post(TRIAL_ROUTE, headers=headers, json=body)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.headers["cache-control"], "no-store")
            receipt = response.json()
            self.assertEqual(receipt, {"model_id": receipt["model_id"], "revision": 1, "state": "TRIAL"})
            self.assertRegex(receipt["model_id"], r"^admin-trial-[a-f0-9-]{36}$")
            params = transaction.call_args.kwargs
            shape = client.meta.service_model.operation_model("TransactWriteItems").input_shape
            validate_parameters(params, shape)
            authorization, current, audit = params["TransactItems"]
            check = authorization["ConditionCheck"]
            self.assertEqual((check["TableName"], check["Key"], check["ReturnValuesOnConditionCheckFailure"]),
                             (AUTH_TABLE, {"pk": {"S": "USER#demo-admin"}}, "NONE"))
            self.assertEqual(check["ExpressionAttributeValues"][":epoch"], {"N": "7"})
            for field in ("attribute_exists(pk)", "#epoch = :epoch", "deletion_lock_request", "suspended", "admin_blocked"):
                self.assertIn(field, check["ConditionExpression"])
            decode = TypeDeserializer().deserialize
            rows = []
            for item in (current["Put"], audit["Put"]):
                self.assertEqual(item["TableName"], REGISTRY_TABLE)
                self.assertEqual(item["ConditionExpression"], "attribute_not_exists(pk)")
                self.assertEqual(item["ReturnValuesOnConditionCheckFailure"], "NONE")
                rows.append({key: decode(value) for key, value in item["Item"].items()})
            self.assertEqual((rows[0]["pk"], rows[0]["sk"]), ("MODEL#" + receipt["model_id"], "META"))
            self.assertEqual(rows[0]["provider_model_id"], body["provider_model_id"])
            self.assertEqual(rows[0]["artifact_sha256"], body["artifact_sha256"])
            self.assertFalse(rows[0]["regression_passed"])
            self.assertEqual(rows[1]["changed_by"], session.subject)
            self.assertEqual(rows[1]["pk"], "MODELREVIEW#" + receipt["model_id"])
            resource = Mock()
            resource.Table.return_value.get_item.return_value = {"Item": rows[0]}
            registry = DynamoRegistry(REGISTRY_TABLE, "2026-11", resource=resource, client=client)
            model = registry.model(receipt["model_id"])
            self.assertEqual(model.model_id, receipt["model_id"])
            self.assertTrue(model.custom)
            self.assertFalse(_active(model))
            rows[0].pop("review_schema")
            now = "2026-11-30T00:00:00+00:00"
            rows[0].update(state="ACTIVE", regression_passed=True, approved_at=now, activated_at=now, custom=False)
            self.assertFalse(_active(registry.model(receipt["model_id"])))

            def canceled(*codes):
                return client.exceptions.TransactionCanceledException(
                    {"Error": {"Code": "TransactionCanceledException"},
                     "CancellationReasons": [{"Code": code} for code in codes]}, "TransactWriteItems")

            transaction.side_effect = canceled("None", "ConditionalCheckFailed", "ConditionalCheckFailed")
            for attempted in (body, body | {"requested_tier": "TIER_1"}):
                replay = await self.client.post(TRIAL_ROUTE, headers=headers, json=attempted)
                self.assertEqual(replay.status_code, 409)
                self.assertEqual(replay.json()["detail"]["model_id"], receipt["model_id"])
                self.assertEqual(transaction.call_args.kwargs["TransactItems"][1]["Put"]["Item"]["pk"],
                                 current["Put"]["Item"]["pk"])
            transaction.side_effect = canceled("None", "ConditionalCheckFailed", "None")
            partial = await self.client.post(TRIAL_ROUTE, headers=headers, json=body)
            self.assertEqual(partial.status_code, 409)
            self.assertNotIn(receipt["model_id"], partial.text)
            transaction.side_effect = None
            fresh = await self.client.post(TRIAL_ROUTE, headers=headers | {"Idempotency-Key": str(uuid4())}, json=body)
            self.assertEqual(fresh.status_code, 201)
            self.assertNotEqual(fresh.json()["model_id"], receipt["model_id"])

            transaction.side_effect = canceled("ConditionalCheckFailed", "ConditionalCheckFailed", "ConditionalCheckFailed")
            denied = await self.client.post(TRIAL_ROUTE, headers=headers, json=body)
            self.assertEqual(denied.status_code, 401)
            self.assertEqual(denied.headers["cache-control"], "no-store")
            self.assertNotIn(receipt["model_id"], denied.text)
        self.assertNotIn("model_trial_enabled", (await self.client.get("/api/admin/me")).json())

    async def test_direct_totp_refresh_tier_review_and_logout_use_admin_settings(self):
        claims = [{"sub": "demo-admin", "email": "demo@example.test"},
                  {"sub": "demo-admin", "exp": time.time() + 2000, "cognito:groups": ["foodtech-admin"]}]
        cipher = Mock()
        cipher.seal.return_value = b"ciphertext"
        cipher.open.side_effect = lambda *_: bytearray(b"refresh-token")
        with (patch.object(auth, "_admin_password_auth", return_value={
                    "ChallengeName": "SOFTWARE_TOKEN_MFA", "Session": "challenge",
                }) as password,
              patch.object(auth, "_admin_totp_auth", return_value={
                    "AuthenticationResult": {"IdToken": "id", "AccessToken": "access", "RefreshToken": "refresh-token"},
                }) as totp,
              patch.object(auth, "_claims", side_effect=claims * 2),
              patch.object(auth, "_refresh_cipher", return_value=cipher),
              patch.object(auth, "_cognito_refresh", return_value={"IdToken": "new-id", "AccessToken": "new-access"}) as refresh,
              patch.object(auth, "_cognito_revoke") as revoke):
            self.assertEqual((await self.client.post("/api/auth/admin/password", json={
                "username": "demo@example.test", "password": "fixture-password",
            })).status_code, 200)
            self.assertEqual((await self.client.post("/api/auth/admin/totp", json={"code": "123456"})).status_code, 200)
            password.assert_called_once_with("admin123", "demo@example.test", "fixture-password")
            totp.assert_called_once_with("admin123", "demo@example.test", "challenge", "123456")
            me = (await self.client.get("/api/admin/me")).json()
            self.assertEqual(me["surface"], "admin")
            headers = {"X-CSRF-Token": me["csrf"]}
            self.assertEqual((await self.client.post("/api/admin/session/refresh")).status_code, 403)
            self.assertEqual((await self.client.post("/api/admin/session/refresh", headers=headers)).status_code, 200)
            refresh.assert_called_once_with("admin123", "refresh-token")

            store = MemoryTierStore()
            application = {"application_id": str(uuid4()), "subject": "fixture-customer", "business_name": "시험 식당",
                           "business_number_last4": "7890", "submitted_at": "2026-11-01T00:00:00Z",
                           "status": "REQUESTED", "tier": "FREE", "version": 1}
            store.submit("fixture-customer", application)
            with patch.object(tier, "get_tier_store", return_value=store):
                pending = await self.client.get("/api/admin/tier-requests/pending")
                self.assertEqual(len(pending.json()["applications"]), 1)
                decision = f"/api/admin/tier-requests/fixture-customer/{application['application_id']}/decision"
                self.assertEqual((await self.client.post(decision, json={"decision": "APPROVED_FOR_DEMO"})).status_code, 403)
                accepted = await self.client.post(decision, headers=headers, json={"decision": "APPROVED_FOR_DEMO"})
                self.assertEqual(accepted.status_code, 200)
                self.assertEqual(accepted.json()["application"]["status"], "APPROVED_FOR_DEMO")

            result = await self.client.post("/api/admin/logout", headers=headers)
            self.assertEqual(result.status_code, 200)
            self.assertEqual(parse_qs(urlsplit(result.json()["logoutUrl"]).query), {
                "client_id": ["admin123"], "logout_uri": [ENV["FOODTECH_ADMIN_WEB"]],
            })
            revoke.assert_called_once_with("admin123", "refresh-token")
            self.assertEqual((await self.client.get("/api/admin/me")).status_code, 401)

    async def test_valid_admin_totp_missing_principal_never_enrolls(self):
        self.store.principals.clear()
        flow_id = "known-fixture-flow"
        self.store.save_flow(flow_id, LoginFlow("admin_totp", "demo@example.test", "challenge", int(time.time()) + 60))
        self.client.cookies.set(auth.FLOW_COOKIE, flow_id)
        claims = [{"sub": "demo-admin"}, {"sub": "demo-admin", "cognito:groups": ["foodtech-admin"]}]
        with (patch.object(auth, "_admin_totp_auth", return_value={
                    "AuthenticationResult": {"IdToken": "id", "AccessToken": "access"},
                }),
              patch.object(auth, "_claims", side_effect=claims),
              patch.object(self.store, "enrollment_fence") as fence,
              patch.object(self.store, "enroll_principal") as enroll):
            response = await self.client.post("/api/auth/admin/totp", json={"code": "123456"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.store.sessions, {})
        fence.assert_not_called()
        enroll.assert_not_called()

    async def test_malformed_login_body_never_returns_submitted_values(self):
        fixture_value = "sensitive-test-input"
        for path in ("/api/auth/admin/password", "/api/auth/admin/totp"):
            with self.subTest(path=path):
                response = await self.client.post(path, json=[{"input": fixture_value}])
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.headers["cache-control"], "no-store")
                self.assertNotIn(fixture_value, response.text)
                self.assertEqual(response.json(), {"detail": "요청 형식이 올바르지 않습니다."})

    async def test_principal_removal_during_refresh_denies_and_deletes_session(self):
        subject = "demo-admin"
        session_id = "refresh-test-session"
        now = int(time.time())
        self.store.save_session(session_id, Session(
            "admin", subject, None, "test-csrf", now + 600, 0,
            access_token="old-access", refresh_ciphertext=b"ciphertext",
            refresh_deadline=now + 600, access_expires=now + 30,
        ))
        self.client.cookies.set(auth.SESSION_COOKIE, session_id)
        cipher = Mock()
        cipher.open.return_value = bytearray(b"old-refresh-token")

        def refresh_and_remove_principal(*_args):
            self.store.principals.pop(subject)
            return {"IdToken": "id", "AccessToken": "new-access", "RefreshToken": "new-refresh-token"}

        claims = [{"sub": subject}, {"sub": subject, "cognito:groups": ["foodtech-admin"]}]
        with (patch.object(auth, "_refresh_cipher", return_value=cipher),
              patch.object(auth, "_cognito_refresh", side_effect=refresh_and_remove_principal),
              patch.object(auth, "_claims", side_effect=claims),
              patch.object(auth, "_cognito_revoke") as revoke):
            response = await self.client.post("/api/admin/session/refresh", headers={"X-CSRF-Token": "test-csrf"})
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(self.store.read_session(session_id))
        cipher.seal.assert_not_called()
        revoke.assert_called_once_with("admin123", "new-refresh-token")
