import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import httpx

from foodtech_business_api import auth, serve_customer_core_api as core
from foodtech_business_api.main import app as full_app
from foodtech_business_api.serve_tonkatsu_business_api import app as tonkatsu_app


ROOT = Path(__file__).resolve().parents[3]
EXECUTION = "509b8265-192c-4978-8464-2ca02fb56a4c"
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


class CustomerCoreSurfaceTests(unittest.IsolatedAsyncioTestCase):
    async def test_core_preserves_customer_auth_and_isolates_claim_and_admin_routes(self):
        with patch.dict(os.environ, SECURE_DEV, clear=True), patch.object(auth, "get_store") as store:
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

    async def test_existing_full_and_tonkatsu_surfaces_keep_claim_dispatch(self):
        for app in (full_app, tonkatsu_app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://example.test") as client:
                self.assertEqual((await client.get(CLAIM_ROUTES[2][1])).status_code, 401)
