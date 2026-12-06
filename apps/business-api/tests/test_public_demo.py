import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from foodtech_business_api import ai, credentials
from foodtech_business_api.main import app
from foodtech_contracts.public_demo import external_demo_allowed


PRESENTER = "561cff3a-0013-4d3f-b8a3-0c5c35662c59"
OTHER = "0adcf4f1-cc3c-4e1b-bfe9-a1831960001b"


def config():
    return {"FOODTECH_PUBLIC_DEMO": "true", "FOODTECH_PUBLIC_DEMO_PRESENTER_SUB": PRESENTER,
            "FOODTECH_PUBLIC_DEMO_END_EPOCH": str(int(time.time()) + 60)}


class PublicDemoTests(unittest.IsolatedAsyncioTestCase):
    def test_missing_expired_or_malformed_config_denies(self):
        for changes in ({"FOODTECH_PUBLIC_DEMO_END_EPOCH": "0"},
                        {"FOODTECH_PUBLIC_DEMO": "yes"},
                        {"FOODTECH_PUBLIC_DEMO_PRESENTER_SUB": ""},
                        {"FOODTECH_PUBLIC_DEMO_END_EPOCH": ""}):
            with patch.dict(os.environ, config() | changes, clear=True):
                self.assertFalse(external_demo_allowed(PRESENTER))

    async def test_public_chat_returns_non_reflected_demo_text_without_inference(self):
        session = SimpleNamespace(subject=OTHER, csrf="session-csrf", epoch=1)
        headers = {"X-CSRF-Token": session.csrf}
        with patch.dict(os.environ, config(), clear=True), patch.object(ai, "_session", return_value=session), \
             patch.object(ai, "_invoke_local") as model:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as client:
                body = {"messages": [{"role": "user", "content": "온도 경고 synthetic-private-sentinel"}]}
                response = await client.post("/api/customer/ai/chat", json=body, headers=headers)
                no_csrf = await client.post("/api/customer/ai/chat", json=body)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(response.json()["response_source"], "DEMO")
            self.assertNotIn("synthetic-private-sentinel", response.text)
            self.assertEqual(no_csrf.status_code, 403)
            model.assert_not_called()

    async def test_external_gateway_and_key_routes_deny_other_accounts(self):
        session = SimpleNamespace(subject=OTHER, csrf="session-csrf", epoch=1)
        prefix = "/api/customer"
        with patch.dict(os.environ, config(), clear=True), patch.object(ai, "_session", return_value=session), \
             patch.object(credentials, "_session", return_value=session), \
             patch.object(ai, "_external_gateway_connection") as gateway, \
             patch.object(credentials, "_connection") as registration:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test",
                                         headers={"X-CSRF-Token": session.csrf}) as client:
                for path in ("/ai/executions/" + "b" * 36 + "/status",
                             "/ai/executions/" + PRESENTER + "/events", "/credentials/transfer-key"):
                    self.assertEqual((await client.get(prefix + path)).status_code, 403)
                for path, body in (
                    ("/ai/external/preview", {"model_id": "test", "credential_id": "test"}),
                    ("/ai/external/quotes/" + PRESENTER + "/confirm", {"notice_version": "synthetic-external-v2"}),
                    ("/credentials", {"provider": "openai", "key_version": "test", "ciphertext_base64": "test"}),
                ):
                    self.assertEqual((await client.post(prefix + path, json=body)).status_code, 403)
                session.subject = PRESENTER
                self.assertEqual((await client.post(prefix + "/credentials", json={
                    "provider": "google", "key_version": "test", "ciphertext_base64": "test",
                })).status_code, 403)
            gateway.assert_not_called()
            registration.assert_not_called()
