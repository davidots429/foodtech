import asyncio
from functools import partial
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx

from foodtech_ai_gateway import customer_chat_preload as preload
from foodtech_ai_gateway import serve_customer_chat_inference as relay
from foodtech_ai_gateway.customer_chat_inference import MODEL, PREFIX
from foodtech_ai_gateway.ollama import OLLAMA_OPTIONS


LOAD = {"model": MODEL, "done": True, "done_reason": "load"}
RESIDENT = {"name": MODEL, "model": MODEL, "digest": preload.MODEL_REGISTRY_MANIFEST_SHA256,
            "context_length": OLLAMA_OPTIONS["num_ctx"]}
ENV = {PREFIX + name: "fixture" for name in ("SERVER_CERT", "SERVER_KEY", "CLIENT_CA", "CLIENT_CERT")}
ENV[PREFIX + "ENABLED"] = "true"


class ManagedChatStartupTests(unittest.TestCase):
    def test_listener_starts_only_after_load_and_residency(self):
        server = Mock()
        calls = []

        def ollama(request):
            server.assert_not_called()
            self.assertEqual((request.url.host, request.url.port), ("127.0.0.1", 11434))
            calls.append((request.method, request.url.path))
            if request.method == "POST":
                self.assertEqual(json.loads(request.content), {
                    "model": MODEL, "messages": [], "stream": False, "keep_alive": -1,
                    "options": OLLAMA_OPTIONS,
                })
                return httpx.Response(200, json=LOAD)
            return httpx.Response(200, json={"models": [RESIDENT]})

        transport = httpx.MockTransport(ollama)
        with (patch.dict("os.environ", {**ENV, PREFIX + "PRELOAD_ENABLED": "true"}, clear=True),
              patch.object(relay, "inference_server_config") as configure,
              patch.object(relay, "preload_customer_chat_model",
                           partial(preload.preload_customer_chat_model, transport=transport)),
              patch.object(relay.uvicorn, "Server", server)):
            relay.main()
        server.assert_called_once_with(configure.return_value)
        server.return_value.run.assert_called_once_with()
        self.assertEqual(calls, [("POST", "/api/chat"), ("GET", "/api/ps")])

    def test_wrong_actual_digest_or_context_prevents_any_listener(self):
        for override in ({"digest": "0" * 64}, {"digest": []}, {"context_length": 2048},
                         {"context_length": "4096"}, {"name": "otro:8b"}, {"model": "otro:8b"}):
            def ollama(request):
                payload = LOAD if request.method == "POST" else {"models": [{**RESIDENT, **override}]}
                return httpx.Response(200, json=payload)

            with (self.subTest(override=override),
                  patch.dict("os.environ", {**ENV, PREFIX + "PRELOAD_ENABLED": "true"}, clear=True),
                  patch.object(relay, "inference_server_config"),
                  patch.object(relay, "preload_customer_chat_model",
                               partial(preload.preload_customer_chat_model, transport=httpx.MockTransport(ollama))),
                  patch.object(relay.uvicorn, "Server") as server,
                  self.assertRaisesRegex(SystemExit, "not resident")):
                relay.main()
            server.assert_not_called()

    def test_default_static_relay_does_not_require_preload(self):
        with (patch.dict("os.environ", ENV, clear=True),
              patch.object(relay, "inference_server_config"),
              patch.object(relay, "preload_customer_chat_model") as load,
              patch.object(relay.uvicorn, "Server") as server):
            relay.main()
        load.assert_not_called()
        server.return_value.run.assert_called_once_with()


class ManagedChatReadinessTests(unittest.IsolatedAsyncioTestCase):
    async def test_baked_manifest_satisfies_preload_and_readiness(self):
        def status(request):
            loaded = {**RESIDENT, "digest": preload.MODEL_BAKED_MANIFEST_SHA256}
            return httpx.Response(200, json=LOAD if request.method == "POST" else {"models": [loaded]})

        transport = httpx.MockTransport(status)
        writer = Mock(wait_closed=AsyncMock())
        await preload.preload_customer_chat_model(transport=transport)
        with patch.object(asyncio, "open_connection", return_value=(None, writer)) as open_socket:
            await preload.check_customer_chat_readiness(transport=transport)
            open_socket.assert_awaited_once_with("127.0.0.1", preload.PORT)

    async def test_readiness_observes_residency_loss_without_reloading(self):
        models = [RESIDENT]

        def status(request):
            self.assertEqual((request.method, request.url.path), ("GET", "/api/ps"))
            return httpx.Response(200, json={"models": models})

        writer = Mock(wait_closed=AsyncMock())
        with patch.object(asyncio, "open_connection", return_value=(None, writer)) as open_socket:
            transport = httpx.MockTransport(status)
            await preload.check_customer_chat_readiness(transport=transport)
            models.clear()
            with self.assertRaisesRegex(preload.PreloadUnavailable, "not resident"):
                await preload.check_customer_chat_readiness(transport=transport)
            open_socket.assert_awaited_once_with("127.0.0.1", preload.PORT)
            writer.close.assert_called_once_with()

    async def test_preload_status_failure_has_no_redirect_or_retry(self):
        responses = [
            httpx.Response(302, headers={"Location": "http://other.example/api/chat"}),
            httpx.Response(200, json={"model": MODEL, "done": False}),
            httpx.Response(200, headers={"Content-Type": "application/json", "Content-Encoding": "gzip"}),
            httpx.Response(200, headers={"Content-Type": "application/json"},
                           content=b"x" * (preload.MAX_RESPONSE_BYTES + 1)),
        ]
        for response in responses:
            mock = Mock(return_value=response)
            with self.subTest(response=response), self.assertRaises(preload.PreloadUnavailable):
                await preload.preload_customer_chat_model(transport=httpx.MockTransport(mock))
            mock.assert_called_once()

    async def test_preload_timeout_includes_the_residency_query(self):
        async def stall_after_loading(request):
            if request.method == "POST":
                return httpx.Response(200, json=LOAD)
            await asyncio.Event().wait()

        with (patch.object(preload, "STARTUP_SECONDS", 0.05),
              self.assertRaisesRegex(preload.PreloadUnavailable, "preload failed")):
            await preload.preload_customer_chat_model(transport=httpx.MockTransport(stall_after_loading))
