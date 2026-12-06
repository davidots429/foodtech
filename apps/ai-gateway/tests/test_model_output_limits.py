import unittest
from decimal import Decimal
from types import SimpleNamespace

from foodtech_ai_gateway.external_flow import _ceiling
from foodtech_ai_gateway.ollama import OLLAMA_OPTIONS
from foodtech_contracts.inference_limits import external_output_tokens


class ModelOutputLimitTests(unittest.TestCase):
    def test_512_ollama_and_cost_ceiling(self):
        self.assertEqual(OLLAMA_OPTIONS, {"num_ctx": 4096, "num_predict": 512})
        self.assertEqual(external_output_tokens('openai'), 512)
        self.assertEqual(external_output_tokens('google'), 128)
        model = SimpleNamespace(provider="openai", input_cost_ceiling_usd=Decimal("0"),
                                output_cost_ceiling_usd=Decimal("0.000001"), price_version="test")
        self.assertEqual(_ceiling(model), Decimal("0.000512"))
