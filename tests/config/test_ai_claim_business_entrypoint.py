import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException, Request

from foodtech_business_api import ai, auth
from foodtech_business_api import serve_claim_business_api as serve
from foodtech_business_api.auth_store import MemoryStore, Session
from foodtech_business_api.external_status_events import ExternalStatus
from foodtech_business_api.main import app as full_app

ROOT = Path(__file__).resolve().parents[2]
EXECUTION = "509b8265-192c-4978-8464-2ca02fb56a4c"
STATUS_ROUTE = f"/api/customer/ai/executions/{EXECUTION}/status"
SUBJECT = "e87e2fef-845f-4835-ac0b-d941ede66f08"
AUTH_ENV = {
    "FOODTECH_COGNITO_ISSUER": "https://cognito-idp.ap-southeast-2.amazonaws.com/ap-southeast-2_FixtureId",
    "FOODTECH_AUTH_TABLE": "foodtech-auth-sessions-dev",
}
SPEC = importlib.util.spec_from_file_location("service_entrypoint", ROOT / "infra/containers/ai_service_entrypoint.py")
entrypoint = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(entrypoint)


class ClaimBusinessEntrypointTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_service_exposes_only_claim_routes_and_reuses_customer_auth(self):
        prefix = "/api/customer/ai"
        expected = {
            ("POST", prefix + "/external/preview"),
            ("POST", prefix + "/external/quotes/{quote_id}/confirm"),
            ("GET", prefix + "/executions/{execution_id}/status"),
            ("GET", prefix + "/executions/{execution_id}/events"),
        }
        actual = {(method.upper(), path) for path, operations in serve.app.openapi()["paths"].items()
                  for method in operations}
        self.assertEqual(actual, expected)
        main_paths = full_app.openapi()["paths"]
        self.assertTrue(all(method.lower() in main_paths[path] for method, path in expected))
        transport = httpx.ASGITransport(app=serve.app)
        async with httpx.AsyncClient(transport=transport, base_url="https://example.test") as client:
            self.assertEqual((await client.get("/healthz")).json(), {"status": "ok"})
            self.assertEqual((await client.get("/openapi.json")).status_code, 404)
            self.assertEqual((await client.post(prefix + "/chat", json={})).status_code, 404)
            response = await client.get(prefix + "/executions/509b8265-192c-4978-8464-2ca02fb56a4c/events")
            self.assertEqual(response.status_code, 401)

    async def test_customer_session_uses_only_private_app_issuer_and_shared_store(self):
        store = MemoryStore()
        expires = int(time.time()) + 60
        store.principals[SUBJECT] = {"epoch": 7}
        store.save_session("customer-id", Session("customer", SUBJECT, None, "csrf", expires, 7))
        store.save_session("admin-id", Session("admin", SUBJECT, None, "csrf", expires, 7))
        cognito = Mock()
        cognito.admin_get_user.return_value = {
            "Enabled": True, "UserStatus": "CONFIRMED", "UserAttributes": [{"Name": "sub", "Value": SUBJECT}],
        }
        status = AsyncMock(return_value=ExternalStatus(execution_id=EXECUTION, state="PENDING"))
        with patch.dict(os.environ, AUTH_ENV, clear=True), \
                patch.object(serve.app.state, "customer_auth_store", return_value=store), \
                patch.object(auth, "get_store", return_value=store), \
                patch.object(auth.boto3, "client", return_value=cognito) as cognito_client, \
                patch.object(ai, "_external_execution_status", status):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=serve.app),
                                         base_url="https://example.test") as client:
                headers = {"Cookie": "ft_session=customer-id"}
                response = await client.get(STATUS_ROUTE, headers=headers)
                self.assertEqual((response.status_code, response.json()["state"]), (200, "PENDING"))
                response = await client.get(STATUS_ROUTE, headers={"Cookie": "ft_session=admin-id"})
                self.assertEqual(response.status_code, 401)
                request = Request({"type": "http", "app": serve.app,
                                   "headers": [(b"cookie", b"ft_session=admin-id")]})
                with self.assertRaises(HTTPException) as admin:
                    await auth._session(request, "admin")
                self.assertEqual(admin.exception.status_code, 404)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=full_app),
                                             base_url="https://example.test") as full_client:
                    self.assertEqual((await full_client.get(STATUS_ROUTE, headers=headers)).status_code, 503)
                store.principals[SUBJECT]["epoch"] = 8
                self.assertEqual((await client.get(STATUS_ROUTE, headers=headers)).status_code, 401)

        cognito_client.assert_called_once_with("cognito-idp", region_name="ap-southeast-2")
        cognito.admin_get_user.assert_called_once_with(UserPoolId="ap-southeast-2_FixtureId", Username=SUBJECT)
        cognito.get_paginator.assert_not_called()
        status.assert_awaited_once_with(EXECUTION, SUBJECT)
        self.assertIsNone(store.read_session("customer-id"))

    async def test_malformed_private_settings_fail_before_accessing_store(self):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=serve.app),
                                     base_url="https://example.test") as client:
            for changes in (
                {"FOODTECH_AUTH_TABLE": ""},
                {"FOODTECH_AUTH_TABLE": "other-auth-table"},
                {"FOODTECH_COGNITO_ISSUER": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_Fixture"},
                {"FOODTECH_COGNITO_ISSUER": AUTH_ENV["FOODTECH_COGNITO_ISSUER"] + "?redirect=1"},
            ):
                with self.subTest(changes=changes), patch.dict(os.environ, AUTH_ENV | changes, clear=True), \
                        patch.object(serve.app.state, "customer_auth_store") as get_store:
                    response = await client.get(STATUS_ROUTE, headers={"Cookie": "ft_session=customer-id"})
                    self.assertEqual(response.status_code, 503)
                    get_store.assert_not_called()

    def test_private_mode_requires_the_reviewed_origin_and_three_tls_files(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(serve.uvicorn, "run") as run:
            env = {"FOODTECH_EXTERNAL_GATEWAY_ENABLED": "true",
                   "FOODTECH_EXTERNAL_GATEWAY_URL": serve.INTAKE_ORIGIN, **AUTH_ENV}
            for name in serve.TLS_PATHS:
                path = Path(directory, name)
                path.touch()
                env[name] = str(path)
            for changes in (
                {"FOODTECH_EXTERNAL_GATEWAY_ENABLED": "false"},
                {"FOODTECH_EXTERNAL_GATEWAY_URL": "https://other.internal:8443"},
                {"FOODTECH_EXTERNAL_GATEWAY_URL": serve.INTAKE_ORIGIN + "/"},
                {serve.TLS_PATHS[2]: ""},
                {"FOODTECH_AUTH_TABLE": ""},
            ):
                with self.subTest(changes=changes), patch.dict(os.environ, env | changes, clear=True):
                    with self.assertRaises(SystemExit):
                        serve.main()
            run.assert_not_called()
            with patch.dict(os.environ, env, clear=True):
                serve.main()
            run.assert_called_once_with("foodtech_business_api.serve_claim_business_api:app", host="0.0.0.0", port=8080,
                                        proxy_headers=False, access_log=False)

    def test_container_maps_the_three_injected_pems_to_private_files(self):
        service = "claim-business-api"
        with tempfile.TemporaryDirectory() as directory:
            material = {"FOODTECH_CLAIM_INTAKE_SERVER_CERT_PEM": "-----BEGIN server",
                        "FOODTECH_CLAIM_INTAKE_CLIENT_CERT_PEM": "-----BEGIN client",
                        "FOODTECH_CLAIM_INTAKE_CLIENT_KEY_PEM": "-----BEGIN key"}
            with patch.dict(os.environ, {"FOODTECH_SERVICE": service, **material}, clear=True), \
                    patch.object(entrypoint.tempfile, "mkdtemp", return_value=directory) as create_directory, \
                    patch.object(entrypoint.os, "execvpe") as execute:
                entrypoint.main()
                create_directory.assert_called_once_with(prefix="foodtech-tls-", dir="/run/foodtech-tls")
                execute.assert_called_once()
                self.assertEqual(execute.call_args.args[1],
                                 ["python", "-m", "foodtech_business_api.serve_claim_business_api"])
                for name, expected in zip(serve.TLS_PATHS, material.values(), strict=True):
                    path = Path(os.environ[name])
                    self.assertEqual(path.parent, Path(directory))
                    self.assertEqual(path.read_text(), expected)
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertTrue(material.keys().isdisjoint(os.environ))
