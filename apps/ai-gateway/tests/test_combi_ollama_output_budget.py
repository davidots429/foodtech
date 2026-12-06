"""The exact Combi schema retains room for pan positions under the common ceiling."""
from copy import deepcopy
import json
import unittest

import httpx
from foodtech_ai_gateway.ollama import OllamaClient, OLLAMA_OPTIONS
from foodtech_contracts.recommendation_output import combi_recommendation_schema, fixed_recommendation_schema


class CombiOutputBudgetTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.requests = []
        def reply(request):
            self.requests.append(json.loads(request.content))
            return httpx.Response(200, json={"done":True, "message":{"role":"assistant", "content":"{}"}})
        self.client = OllamaClient(transport=httpx.MockTransport(reply))
        self.messages = [{"role":"user", "content":"synthetic"}]

    async def test_exact_menu_schemas_keep_the_common_output_ceiling(self):
        for menu in ("RICE","MACKEREL"):
            for racks,pans,humidity in ((1,10,True),(2,20,True),(2,20,False)):
                if menu == "RICE" and not humidity:
                    continue
                with self.subTest(menu=menu, pans=pans, humidity=humidity):
                    schema = combi_recommendation_schema(menu,rack_count=racks,pan_count=pans,humidity_available=humidity)
                    await self.client.structured_chat("llama3.1:8b", self.messages, schema)
                    body = self.requests[-1]
                    self.assertEqual(body["format"],schema)
                    self.assertEqual(body["options"],{"num_ctx":4096,"num_predict":512})
                    self.assertFalse(body["stream"])

    async def test_chat_generic_wrong_model_and_modified_schema_keep_the_common_ceiling(self):
        exact = combi_recommendation_schema("RICE",rack_count=1,pan_count=10,humidity_available=True)
        malformed = deepcopy(exact)
        malformed["properties"]["pan_positions"]["items"]["additionalProperties"] = 0
        for model,schema in (("llama3.1:8b",fixed_recommendation_schema("TONKATSU")),
                             ("llama3.1:8b",malformed),("other",exact)):
            await self.client.structured_chat(model,self.messages,schema)
            self.assertEqual(self.requests[-1]["options"],OLLAMA_OPTIONS)
        await self.client.chat("llama3.1:8b", self.messages)
        self.assertEqual(self.requests[-1]["options"],OLLAMA_OPTIONS)


if __name__ == "__main__":
    unittest.main()
