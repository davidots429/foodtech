import asyncio
import json
import os
import unittest
from contextlib import contextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2

from foodtech_ai_gateway import provider as transport_module
from foodtech_ai_gateway.provider import LiteLLMProvider, ProviderFailure


@contextmanager
def isolated_provider_http(handler):
    def build_response(response_class, request):
        status, payload, headers = handler(request)
        return response_class(status, json=payload, headers=headers)

    def openai_client(**options):
        return httpx2.AsyncClient(transport=httpx2.MockTransport(
            lambda request: build_response(httpx2.Response, request)), **options)

    def provider_transport(**options):
        assert options == {"verify": True, "trust_env": False, "retries": 0}
        return httpx.MockTransport(lambda request: build_response(httpx.Response, request))

    with patch.object(transport_module, "DefaultAsyncHttpxClient", side_effect=openai_client), \
         patch.object(httpx, "AsyncHTTPTransport", side_effect=provider_transport), \
         patch("socket.getaddrinfo", side_effect=AssertionError("Test provider traffic must use the mock transport")):
        yield


class LiteLLMProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_explicit_per_request_key_and_provider_prefix(self):
        with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
            import litellm
        response = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="synthetic reply"))],
            usage=SimpleNamespace(prompt_tokens=4, completion_tokens=3))
        call = AsyncMock(return_value=response)
        with patch.object(litellm, "acompletion", call), \
             patch.object(litellm, "completion_cost", return_value=0.012):
            result = await LiteLLMProvider().generate(
                "google", "gemini-test", "synthetic prompt", bytearray(b"dummy-secret"))
        self.assertEqual(result.text, "synthetic reply")
        self.assertEqual(str(result.actual_cost_usd), "0.012")
        self.assertEqual(call.await_args.kwargs["model"], "gemini/gemini-test")
        self.assertEqual(call.await_args.kwargs["api_key"], "dummy-secret")
        self.assertEqual(call.await_args.kwargs["num_retries"], 0)

    async def test_error_text_and_key_are_not_returned(self):
        with patch.dict(os.environ, {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
            import litellm
        with patch.object(litellm, "acompletion", AsyncMock(
            side_effect=RuntimeError("dummy-secret was rejected"))):
            with self.assertRaises(ProviderFailure) as raised:
                await LiteLLMProvider().generate(
                    "openai", "gpt-test", "synthetic prompt", bytearray(b"dummy-secret"))
        self.assertEqual(str(raised.exception), "PROVIDER_CALL_FAILED")
        self.assertIsNone(raised.exception.__cause__)

    async def test_total_deadline_cancels_in_flight_provider_call_without_retry(self):
        import litellm

        cancelled = asyncio.Event()

        async def slow_response(**_options):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        call = AsyncMock(side_effect=slow_response)
        with patch.object(litellm, "acompletion", call), \
             patch.object(transport_module, "_TIMEOUT", 0.1), \
             patch("socket.getaddrinfo", side_effect=AssertionError("Unexpected provider network traffic")):
            with self.assertRaises(ProviderFailure) as raised:
                await asyncio.wait_for(
                    LiteLLMProvider().generate(
                        "openai", "gpt-4o-mini", "synthetic prompt", bytearray(b"dummy-secret")),
                    timeout=3,
                )

        self.assertEqual(raised.exception.code, "PROVIDER_TIMEOUT")
        self.assertTrue(cancelled.is_set())
        call.assert_awaited_once()

    async def test_real_adapter_dispatch_uses_the_registered_provider_origin_and_key(self):
        import litellm

        cases = (
            ("openai", "gpt-4o-mini", "api.openai.com", "/v1/chat/completions", "Authorization", "Bearer dummy-secret", {
                "id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": "gpt-4o-mini",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "synthetic reply"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 3, "total_tokens": 7},
            }),
            ("openai", "gpt-5-pro", "api.openai.com", "/v1/responses", "Authorization", "Bearer dummy-secret", {
                "id": "resp_test", "object": "response", "created_at": 0, "model": "gpt-5-pro",
                "status": "completed",
                "output": [{"id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                            "content": [{"type": "output_text", "text": "synthetic reply", "annotations": []}]}],
                "usage": {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7,
                          "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}},
            }),
            ("anthropic", "claude-haiku-4-5", "api.anthropic.com", "/v1/messages", "x-api-key", "dummy-secret", {
                "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-haiku-4-5",
                "content": [{"type": "text", "text": "synthetic reply"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 4, "output_tokens": 3},
            }),
            ("google", "gemini-2.5-flash", "generativelanguage.googleapis.com",
             "/v1beta/models/gemini-2.5-flash:generateContent", "x-goog-api-key", "dummy-secret", {
                "candidates": [{"content": {"parts": [{"text": "synthetic reply"}], "role": "model"},
                                "finishReason": "STOP", "index": 0}],
                "usageMetadata": {"promptTokenCount": 4, "candidatesTokenCount": 3, "totalTokenCount": 7},
            }),
        )
        env = {"OPENAI_BASE_URL": "https://other.invalid/v1", "ANTHROPIC_API_BASE": "https://other.invalid",
               "GEMINI_API_BASE": "https://other.invalid", "HTTPS_PROXY": "http://other.invalid:3128"}
        for provider, model, host, path, key_header, expected_key, response in cases:
            requests = []

            def reply(request):
                requests.append(request)
                return 200, response, {}

            with self.subTest(provider=provider, model=model), patch.dict(os.environ, env), isolated_provider_http(reply):
                result = await LiteLLMProvider().generate(provider, model, "synthetic prompt", bytearray(b"dummy-secret"))
                self.assertEqual((result.text, result.prompt_tokens, result.output_tokens), ("synthetic reply", 4, 3))
                prices = litellm.get_model_info(f"{provider if provider != 'google' else 'gemini'}/{model}")
                expected_cost = (4 * Decimal(str(prices["input_cost_per_token"]))
                                 + 3 * Decimal(str(prices["output_cost_per_token"])))
                self.assertAlmostEqual(result.actual_cost_usd, expected_cost, places=12)
                request, = requests
                self.assertEqual((request.method, request.url.scheme, request.url.host, request.url.path),
                                 ("POST", "https", host, path))
                self.assertEqual(request.headers[key_header], expected_key)
                if provider == "openai":
                    body = json.loads(request.content)
                    key = "max_output_tokens" if path.endswith("/responses") else (
                        "max_completion_tokens" if "max_completion_tokens" in body else "max_tokens"
                    )
                    self.assertEqual(body[key], 512)
                self.assertNotIn("dummy-secret", str(request.url))

    async def test_redirect_and_provider_retry_do_not_start_another_request(self):
        for status, headers in (
            (307, {"Location": "https://other.invalid/"}),
            (307, {"Location": "https://api.openai.com/v1/chat/completions"}),
            (503, {}),
        ):
            requests = []

            def fail(request):
                requests.append(request.url.host)
                return status, {"error": {"message": "synthetic error"}}, headers

            with self.subTest(status=status, headers=headers), isolated_provider_http(fail):
                with self.assertRaises(ProviderFailure):
                    await LiteLLMProvider().generate(
                        "openai", "gpt-4o-mini", "synthetic prompt", bytearray(b"dummy-secret"))
                self.assertEqual(requests, ["api.openai.com"])


if __name__ == "__main__":
    unittest.main()
