import importlib.util
import io
import json
import pathlib
import unittest
from urllib.parse import parse_qs
from unittest.mock import Mock, patch

from foodtech_business_api import demo_cognito_relay as relay


SOURCE = pathlib.Path(__file__).resolve().parents[3] / "infra/lambda/demo_cognito_relay.py"
SPEC = importlib.util.spec_from_file_location("_demo_relay_lambda_fixture", SOURCE)
fn = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(fn)
ARN = "arn:aws:lambda:ap-southeast-2:123456789012:function:foodtech-public48-customer-cognito-relay"
HOST = "foodtech-example.auth.ap-southeast-2.amazoncognito.com"
ENV = {"FOODTECH_RUNTIME_DATA_PROFILE": "isolated-demo", "FOODTECH_RUNTIME_DEMO_NAME": "public48",
       relay.SETTING: ARN}
CONFIG = {"SURFACE": "customer", "POOL_ID": "ap-southeast-2_example",
          "COGNITO_TOKEN_HOST": HOST, "CUSTOMER_CLIENT_ID": "exampleclient"}


class RelayTests(unittest.TestCase):
    def test_runtime_requires_own_relay(self):
        with patch.dict("os.environ", ENV, clear=True):
            self.assertEqual(relay.relay_arn("customer"), ARN)
            with self.assertRaises(ValueError):
                relay.relay_arn("admin")
        with patch.dict("os.environ", {**ENV, relay.SETTING: ""}, clear=True):
            with self.assertRaises(ValueError):
                relay.relay_arn()
        with patch.dict("os.environ", {relay.SETTING: ARN}, clear=True):
            with self.assertRaises(ValueError):
                relay.relay_arn()
        with patch.dict("os.environ", {}, clear=True):
            self.assertIsNone(relay.relay_arn())

    def test_one_private_invocation_and_no_error_detail(self):
        client = Mock()
        client.invoke.return_value = {"StatusCode": 200, "Payload": io.BytesIO(b'{"ok":true,"data":{"keys":[]}}')}
        with patch.object(relay, "_lambda_client", return_value=client):
            self.assertEqual(relay.invoke(ARN, "jwks"), {"keys": []})
        self.assertEqual(client.invoke.call_args.kwargs["FunctionName"], ARN)
        self.assertEqual(client.invoke.call_args.kwargs["LogType"], "None")
        self.assertEqual(json.loads(client.invoke.call_args.kwargs["Payload"]), {"operation": "jwks"})
        client.invoke.return_value = {"StatusCode": 200, "FunctionError": "Unhandled", "Payload": io.BytesIO(b"PRIVATE")}
        with patch.object(relay, "_lambda_client", return_value=client), self.assertRaisesRegex(
                ValueError, "^Cognito relay request failed$"):
            relay.invoke(ARN, "jwks")

    def test_customer_exchange_is_fixed_and_admin_cannot_exchange(self):
        event = {"operation": "exchange", "code": "opaque-code", "verifier": "v" * 43}
        raw = {"access_token": "access", "id_token": "id", "refresh_token": "refresh", "other": "discard"}
        with patch.dict("os.environ", CONFIG, clear=True), patch.object(fn, "_request", return_value=raw) as req:
            self.assertEqual(fn.handler(event, None), {"ok": True, "data": {k: raw[k] for k in raw if k != "other"}})
            host, method, path, body = req.call_args.args
            self.assertEqual((host, method, path), (HOST, "POST", "/oauth2/token"))
            self.assertEqual(parse_qs(body.decode())["redirect_uri"], [fn._CALLBACK])
            self.assertEqual(fn.handler({**event, "url": "https://example.com"}, None), {"ok": False})
            self.assertEqual(fn.handler({**event, "verifier": "bad"}, None), {"ok": False})
            self.assertEqual(req.call_count, 1)
        with patch.dict("os.environ", {**CONFIG, "SURFACE": "admin"}, clear=True), patch.object(fn, "_request") as req:
            self.assertEqual(fn.handler(event, None), {"ok": False})
            req.assert_not_called()

    def test_jwks_is_single_pool_and_only_returns_public_fields(self):
        key = {"kid": "key", "kty": "RSA", "alg": "RS256", "use": "sig", "n": "modulus", "e": "AQAB"}
        with patch.dict("os.environ", {**CONFIG, "SURFACE": "admin"}, clear=True), patch.object(
                fn, "_request", return_value={"keys": [{**key, "unknown": "discard"}]}) as req:
            self.assertEqual(fn.handler({"operation": "jwks"}, None), {"ok": True, "data": {"keys": [key]}})
            req.assert_called_once_with("cognito-idp.ap-southeast-2.amazonaws.com", "GET",
                                        "/ap-southeast-2_example/.well-known/jwks.json")
            self.assertEqual(fn.handler({"operation": "jwks", "pool": "other"}, None), {"ok": False})

    def test_cognito_http_never_follows_redirects(self):
        with patch.object(fn.http.client, "HTTPSConnection") as factory:
            conn = factory.return_value
            conn.getresponse.return_value.status = 302
            with self.assertRaises(ValueError):
                fn._request(HOST, "POST", "/oauth2/token", b"example")
            self.assertEqual(conn.request.call_count, 1)
            conn.close.assert_called_once()
