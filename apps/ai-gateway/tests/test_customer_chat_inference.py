import asyncio
import json
import socket
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from combi_tls_fixture import certificates
from foodtech_ai_gateway import customer_chat_inference as contract
from foodtech_ai_gateway.ollama import OLLAMA_OPTIONS, OllamaClient, OllamaFailure
from foodtech_ai_gateway.serve_customer_chat import configured_ollama
from foodtech_ai_gateway.serve_customer_chat_inference import CLIENT_URI, inference_server_config, main
from test_combi_pinned_tls import listening


MODEL = contract.MODEL
PREFIX = contract.PREFIX
MESSAGES = [{"role": "user", "content": "합성 질문"}]
CHAT_BODY = {"model": MODEL, "messages": [{"role": "system", "content": contract.CHAT_SYSTEM}, *MESSAGES],
             "stream": False, "options": OLLAMA_OPTIONS}


class CustomerChatInferenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temporary = self.enterContext(TemporaryDirectory())
        self.certs = await asyncio.to_thread(certificates, Path(temporary), server_dns=contract.HOST,
                                             broker_uri=CLIENT_URI)
        self.seen = []

        async def local_ollama(request):
            self.seen.append((str(request.url), json.loads(request.content)))
            return httpx.Response(200, json={"done": True, "message": {"role": "assistant", "content": "합성 답변"},
                                            "prompt_eval_count": 4, "eval_count": 3})

        self.local = OllamaClient(transport=httpx.MockTransport(local_ollama))

    def configuration(self, _app, *, server_cert, server_key, broker_ca, broker_certificate, port):
        return inference_server_config(server_cert=server_cert, server_key=server_key, client_ca=broker_ca,
                                       client_certificate=broker_certificate, port=port, ollama=self.local)

    def settings(self, origin, client="broker"):
        return {PREFIX + "ORIGIN": origin, PREFIX + "SERVER_CERT": self.certs["server"][0],
                PREFIX + "CLIENT_CERT": self.certs[client][0], PREFIX + "CLIENT_KEY": self.certs[client][1]}

    async def test_native_mtls_requires_pinned_leaf_in_both_directions_and_calls_only_host_loopback(self):
        lookup = socket.getaddrinfo

        def resolve(host, *args, **kwargs):
            if host in (contract.HOST, contract.HOST.encode()):
                host = "127.0.0.1"
            return lookup(host, *args, **kwargs)

        with patch.object(socket, "getaddrinfo", side_effect=resolve):
            async with listening(None, self.certs, server_config=self.configuration) as (local_url, config):
                origin = local_url.replace("127.0.0.1", contract.HOST)
                with patch.object(contract, "ORIGIN", origin):
                    ollama = configured_ollama(self.settings(origin), "0.0.0.0")
                    result = await ollama.chat(MODEL, MESSAGES)
                    self.assertEqual((result.text, result.prompt_tokens, result.output_tokens), ("합성 답변", 4, 3))
                    self.assertFalse(config.access_log)
                    for invoke in (ollama.generate(MODEL, "잘못된 요청"), ollama.chat("other", MESSAGES),
                                   ollama.structured_chat(MODEL, MESSAGES, {})):
                        with self.assertRaisesRegex(OllamaFailure, "OLLAMA_PRIVATE_REQUEST_INVALID"):
                            await invoke
                    wrong_peer = configured_ollama(self.settings(origin, client="other_broker"), "0.0.0.0")
                    with self.assertRaisesRegex(OllamaFailure, "OLLAMA_UNAVAILABLE|OLLAMA_TRANSPORT_ERROR"):
                        await wrong_peer.chat(MODEL, MESSAGES)
            async with listening(None, self.certs, server_config=self.configuration, same_key=True) as (local_url, _):
                origin = local_url.replace("127.0.0.1", contract.HOST)
                with patch.object(contract, "ORIGIN", origin):
                    with self.assertRaisesRegex(OllamaFailure, "OLLAMA_UNAVAILABLE"):
                        await configured_ollama(self.settings(origin), "0.0.0.0").chat(MODEL, MESSAGES)
        self.assertEqual(self.seen, [("http://127.0.0.1:11434/api/chat", CHAT_BODY)])

    async def test_relay_validates_wire_contract_before_forwarding(self):
        async with listening(None, self.certs, server_config=self.configuration) as (_url, config):
            async def relay(scope, receive, send):
                from foodtech_ai_gateway.serve_customer_chat_inference import PEER_STATE
                from foodtech_ai_gateway.combi_tls import client_leaf_pin
                scope["state"] = {PEER_STATE: client_leaf_pin(self.certs["broker"][0], client_uri=CLIENT_URI)}
                await config.app(scope, receive, send)

            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=relay),
                                         base_url="https://relay.example.test") as client:
                for change in ({"stream": True}, {"format": {}}, {"model": "another"}, {"prompt": "raw"},
                               {"options": {"num_ctx": 4096.0, "num_predict": 128}},
                               {"messages": [{"role": "system", "content": "대체 안내"}, *MESSAGES]},
                               {"messages": [CHAT_BODY["messages"][0], {"role": "assistant", "content": "바뀐 역할"}]},
                               {"messages": [CHAT_BODY["messages"][0], {"role": "user", "content": "x" * 2001}]}):
                    with self.subTest(change=tuple(change)):
                        response = await client.post("/api/chat", json={**CHAT_BODY, **change})
                        self.assertEqual(response.status_code, 400)
                        self.assertEqual(response.headers["cache-control"], "no-store")
                        self.assertNotIn("합성 질문", response.text)
                large = await client.post("/api/chat", content=b"x" * (contract.MAX_REQUEST_BYTES + 1),
                                          headers={"Content-Type": "application/json"})
                self.assertEqual(large.status_code, 413)
                self.assertEqual((await client.post("/api/generate", json=CHAT_BODY)).status_code, 404)
                self.assertEqual((await client.post("/api/chat?debug=1", json=CHAT_BODY)).status_code, 400)
        self.assertEqual(self.seen, [])

    async def test_only_loopback_bound_gateway_may_retain_local_ollama_preview(self):
        self.assertEqual(configured_ollama({}, "127.0.0.1").base_url, "http://127.0.0.1:11434")
        for env, bind in (({}, "0.0.0.0"), ({PREFIX + "CLIENT_KEY": "unused"}, "127.0.0.1"),
                          ({PREFIX + "ORIGIN": ""}, "127.0.0.1"),
                          (self.settings("https://other.foodtech.internal:8450"), "127.0.0.1")):
            with self.subTest(bind=bind), self.assertRaises(ValueError):
                configured_ollama(env, bind)

    async def test_role_or_cloud_credentials_are_rejected_before_listening(self):
        for name in ("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ACCESS_KEY_ID"):
            with (self.subTest(name=name), patch.dict("os.environ", {PREFIX + "ENABLED": "true", name: "fixture"},
                                                     clear=True),
                  patch("foodtech_ai_gateway.serve_customer_chat_inference.inference_server_config") as configure,
                  self.assertRaisesRegex(ValueError, "role-free host")):
                main()
            configure.assert_not_called()
