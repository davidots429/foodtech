import os
import time
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from foodtech_ai_gateway.external_flow import _ceiling
from foodtech_ai_gateway.ollama import OLLAMA_OPTIONS
from foodtech_ai_gateway.policy import Caller
from foodtech_ai_gateway.service import GatewayService
from foodtech_contracts.inference_limits import external_output_tokens


class DemoOutputLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_512_ollama_and_cost_ceiling(self):
        self.assertEqual(OLLAMA_OPTIONS, {"num_ctx": 4096, "num_predict": 512})
        self.assertEqual(external_output_tokens('openai'), 512)
        self.assertEqual(external_output_tokens('google'), 128)
        model = SimpleNamespace(provider="openai", input_cost_ceiling_usd=Decimal("0"),
                                output_cost_ceiling_usd=Decimal("0.000001"), price_version="test")
        self.assertEqual(_ceiling(model), Decimal("0.000512"))

    async def test_worker_service_rejects_wrong_subject_before_touching_registry_or_key(self):
        registry, vault, provider = Mock(), Mock(), Mock()
        service = GatewayService(registry, vault=vault, provider=provider)
        with patch.dict(os.environ, {"FOODTECH_PUBLIC_DEMO": "true",
                                     "FOODTECH_PUBLIC_DEMO_PRESENTER_SUB": "561cff3a-0013-4d3f-b8a3-0c5c35662c59",
                                     "FOODTECH_PUBLIC_DEMO_END_EPOCH": str(int(time.time()) + 100)}, clear=True):
            result = await service.execute_external(Caller("business-api", "other"), "test", "synthetic")
        self.assertEqual((result.state, result.error_code), ("DENIED", "EXTERNAL_DEMO_NOT_ALLOWED"))
        self.assertEqual(registry.mock_calls, [])
        self.assertEqual(vault.mock_calls, [])
        self.assertEqual(provider.mock_calls, [])
