import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from foodtech_business_api import combi_read_delivery, credentials
from foodtech_business_api.main import app


class InternalClient:
    def __init__(self):
        self.last_json = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, _url):
        return httpx.Response(200, json={"key_version": "2026-11", "algorithm": "RSA-OAEP-SHA-256",
                                         "public_key_spki_base64": "public", "expires_at": "future"},
                              request=httpx.Request("GET", "https://127.0.0.1"))

    async def post(self, _url, *, json):
        self.last_json = json
        return httpx.Response(201, json={"credential_id": "generated-id", "state": "ACTIVE"},
                              request=httpx.Request("POST", "https://127.0.0.1"))


class CustomerCredentialTests(unittest.IsolatedAsyncioTestCase):
    def test_private_registration_pins_the_fixed_origin_and_disables_redirects(self):
        environment = {
            "FOODTECH_PRIVATE_REGISTRATION_ENABLED": "true",
            "FOODTECH_SERVICE": "customer-core-business-api",
            "FOODTECH_STAGE": "dev",
            "FOODTECH_REGISTRATION_PINNED_SERVER_CERT": "/run/foodtech-tls/server",
            "FOODTECH_REGISTRATION_CORE_CLIENT_CERT": "/run/foodtech-tls/client",
            "FOODTECH_REGISTRATION_CORE_CLIENT_KEY": "/run/foodtech-tls/key",
            "FOODTECH_REGISTRATION_URL": "https://other.example.invalid:8444",
        }
        with patch.dict(os.environ, environment, clear=True), \
             patch.object(combi_read_delivery, "_context") as pinned, \
             patch.object(credentials.httpx, "AsyncClient") as client:
            origin, connection = credentials._connection()
            self.assertEqual(origin, "https://registration.ai-claim.foodtech.internal:8444")
            self.assertEqual(pinned.call_args.args[0].server_certificate, environment["FOODTECH_REGISTRATION_PINNED_SERVER_CERT"])
            self.assertEqual(pinned.call_args.args[0].broker_certificate, environment["FOODTECH_REGISTRATION_CORE_CLIENT_CERT"])
            self.assertEqual(pinned.call_args.args[0].broker_key, environment["FOODTECH_REGISTRATION_CORE_CLIENT_KEY"])
            client.assert_called_once_with(verify=pinned.return_value, timeout=30, trust_env=False, follow_redirects=False)
            self.assertIs(connection, client.return_value)

    def test_invalid_private_registration_never_falls_back_to_loopback(self):
        environment = {"FOODTECH_PRIVATE_REGISTRATION_ENABLED": "true",
                       "FOODTECH_SERVICE": "customer-core-business-api", "FOODTECH_STAGE": "dev"}
        with patch.object(credentials, "_settings") as legacy:
            for overrides in ({}, {"FOODTECH_STAGE": "production"}, {"FOODTECH_SERVICE": "claim-business-api"},
                              {"FOODTECH_PRIVATE_REGISTRATION_ENABLED": "yes"}):
                with self.subTest(overrides=overrides), patch.dict(os.environ, environment | overrides, clear=True):
                    with self.assertRaises(credentials.HTTPException) as failure:
                        credentials._connection()
                    self.assertEqual(failure.exception.status_code, 503)
            legacy.assert_not_called()

    async def test_customer_identity_and_csrf_are_server_owned(self):
        internal = InternalClient()
        async def session(_request, _surface):
            return SimpleNamespace(subject="server-owned-subject", csrf="csrf-test", epoch=2)
        with patch.object(credentials, "_session", side_effect=session), \
             patch.object(credentials, "_settings", return_value=("https://127.0.0.1:8444", "ca", "cert", "key")), \
             patch.object(credentials, "_client", return_value=internal):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="http://test") as client:
                key = await client.get("/api/customer/credentials/transfer-key")
                self.assertEqual(key.status_code, 200)
                self.assertEqual(key.headers["cache-control"], "no-store")
                body = {"provider": "openai", "key_version": "2026-11",
                        "ciphertext_base64": "synthetic-ciphertext"}
                self.assertEqual((await client.post("/api/customer/credentials", json=body)).status_code, 403)
                self.assertEqual((await client.post("/api/customer/credentials", json={**body, "api_key": "leak"},
                                                    headers={"X-CSRF-Token": "csrf-test"})).status_code, 422)
                saved = await client.post("/api/customer/credentials", json=body,
                                          headers={"X-CSRF-Token": "csrf-test"})
                self.assertEqual(saved.status_code, 201)
        self.assertEqual(internal.last_json["tenant_id"], "server-owned-subject")
        self.assertEqual(internal.last_json["expected_epoch"], 2)
        self.assertEqual(internal.last_json["ciphertext_base64"], "synthetic-ciphertext")
        self.assertNotIn("api_key", internal.last_json)

    async def test_registration_conflict_is_reported_without_internal_details(self):
        class ConflictClient(InternalClient):
            async def post(self, _url, *, json):
                return httpx.Response(409, json={'detail': 'TENANT_UNAVAILABLE'},
                                      request=httpx.Request('POST', 'https://127.0.0.1'))
        async def session(_request, _surface):
            return SimpleNamespace(subject='server-owned-subject', csrf='csrf-test', epoch=2)
        with patch.object(credentials, '_session', side_effect=session), \
             patch.object(credentials, '_settings', return_value=('https://127.0.0.1:8444', 'ca', 'cert', 'key')), \
             patch.object(credentials, '_client', return_value=ConflictClient()):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                result = await client.post('/api/customer/credentials', headers={'X-CSRF-Token': 'csrf-test'},
                                           json={'provider': 'openai', 'key_version': 'v1', 'ciphertext_base64': 'opaque'})
        self.assertEqual(result.status_code, 409)
        self.assertNotIn('TENANT_UNAVAILABLE', result.text)


if __name__ == "__main__":
    unittest.main()
