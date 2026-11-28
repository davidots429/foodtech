import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from foodtech_ai_gateway import serve


class GatewayStartupTests(unittest.TestCase):
    def test_authentication_table_is_required_before_listener_starts(self):
        environment = {"FOODTECH_GATEWAY_SERVER_CERT": "cert", "FOODTECH_GATEWAY_SERVER_KEY": "key",
                       "FOODTECH_GATEWAY_BUSINESS_CA": "ca", "FOODTECH_AI_REGISTRY_TABLE": "registry"}
        with patch.dict("os.environ", environment, clear=True), \
                patch("os.path.isfile", return_value=True), patch.object(serve.uvicorn, "run") as run:
            with self.assertRaisesRegex(ValueError, "authentication table is required"):
                serve.main()
            run.assert_not_called()

    def test_configured_tables_allow_listener_start(self):
        environment = {"FOODTECH_GATEWAY_SERVER_CERT": "cert", "FOODTECH_GATEWAY_SERVER_KEY": "key",
                       "FOODTECH_GATEWAY_BUSINESS_CA": "ca", "FOODTECH_AI_REGISTRY_TABLE": "registry",
                       "FOODTECH_AUTH_TABLE": "auth"}
        with patch.dict("os.environ", environment, clear=True), \
                patch("os.path.isfile", return_value=True), patch.object(serve.uvicorn, "run") as run:
            serve.main()
            run.assert_called_once()


    def test_claim_intake_factory_is_bound_before_authenticated_listener_starts(self):
        environment = {"FOODTECH_GATEWAY_SERVER_CERT": "cert", "FOODTECH_GATEWAY_SERVER_KEY": "key",
                       "FOODTECH_GATEWAY_BUSINESS_CA": "ca", "FOODTECH_AI_REGISTRY_TABLE": "registry",
                       "FOODTECH_AUTH_TABLE": "auth", "FOODTECH_AI_CLAIM_ENABLED": "true"}
        with patch.dict("os.environ", environment, clear=True), \
                patch("os.path.isfile", return_value=True), \
                patch.object(serve.app.state, "external_claim_intake_factory", None, create=True), \
                patch.object(serve, "intake_factory") as intake_factory, \
                patch.object(serve.uvicorn, "run") as run:
            serve.main()
            intake_factory.assert_called_once()
            self.assertIs(serve.app.state.external_claim_intake_factory, intake_factory.return_value)
            run.assert_called_once()


    def test_claim_listener_exposes_only_quote_and_status_routes(self):
        environment = {"FOODTECH_GATEWAY_SERVER_CERT": "cert", "FOODTECH_GATEWAY_SERVER_KEY": "key",
                       "FOODTECH_GATEWAY_BUSINESS_CA": "ca", "FOODTECH_AI_REGISTRY_TABLE": "registry",
                       "FOODTECH_AUTH_TABLE": "auth", "FOODTECH_AI_CLAIM_INTAKE_ONLY": "true"}
        with patch.dict("os.environ", environment, clear=True), \
                patch("os.path.isfile", return_value=True), \
                patch.object(serve, "intake_factory", return_value=None) as factory, \
                patch.object(serve.uvicorn, "run") as run:
            with self.assertRaisesRegex(ValueError, "requires the queued intake"):
                serve.main()
            run.assert_not_called()
            factory.return_value = lambda registry: None
            serve.main()
        listener = run.call_args.args[0]
        self.assertEqual({route.path for route in listener.routes}, {
            "/internal/ai/external/preview", "/internal/ai/external/quotes/{quote_id}/confirm",
            "/internal/ai/executions/{execution_id}/status",
        })
        with TestClient(listener) as client:
            response = client.get("/internal/ai/executions/" + "b" * 36 + "/status",
                                  params={"tenant_id": "synthetic"})
            self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
