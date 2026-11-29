import json
import ssl
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from botocore.exceptions import ReadTimeoutError

from foodtech_ai_gateway.ollama import OllamaResult
from foodtech_ai_gateway.policy import Model, Tier
from foodtech_ai_gateway.registry import DynamoRegistry, RegistryConflict
from foodtech_ai_gateway.serve_customer_chat import CLIENT_URI, PEER_STATE, build_app, server_config
from foodtech_ai_gateway.service import GatewayService
from combi_tls_fixture import certificates
from test_combi_pinned_tls import listening
from foodtech_business_api.combi_read_delivery import CombiDeliverySettings, _context
from foodtech_business_api.customer_local_chat import CustomerLocalChat, ORIGIN
from test_registry import AtomicClient, MemoryResource

PIN = "1" * 64
IDENTITY = {"tenant_id": "customer-1", "auth_epoch": 8}
MESSAGES = [{"role": "user", "content": "합성 질문"}]
CREATE = "/internal/ai/executions"


class CustomerChatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resource = MemoryResource()
        self.atomic = AtomicClient(resource.table)
        self.atomic.auth_states["USER#customer-1"] = {"epoch": 8}
        self.registry = DynamoRegistry("test-ai", "2026-11", resource=resource, client=self.atomic,
                                       auth_table="auth-test", local_models={"llama3.1:8b"})
        now = datetime.now(timezone.utc)
        self.registry.create_model(Model("llama3.1:8b", "ollama", Tier.TIER_3, "ACTIVE", True, True, now, now))
        for scope, subject in (("PROVIDER", "ollama"), ("PROJECT", "GLOBAL")):
            self.registry.create_limit(scope, subject, Decimal("0"))
        self.calls = []
        self.change_epoch = False
        self.before_settlement = None

        class Ollama:
            async def chat(_, model, messages):
                self.calls.append((model, messages))
                if self.change_epoch:
                    self.atomic.auth_states["USER#customer-1"]["epoch"] = 9
                self.atomic.before_commit = self.before_settlement
                return OllamaResult("합성 답변", 3, 5)

        self.ollama = Ollama()
        self.chat_registry = DynamoRegistry("test-ai", "2026-11", resource=resource, client=self.atomic,
                                            auth_table="auth-test", local_models={"llama3.1:8b"},
                                            customer_chat_only=True)
        self.service = GatewayService(self.chat_registry)
        self.app = build_app(PIN, ollama=self.ollama, service_factory=lambda _: self.service,
                             trial_limits=lambda: (Decimal("0"), 2))

    def transport(self, pin=None):
        async def app(scope, receive, send):
            # ASGI tests inject the state that only native TLS can populate at runtime.
            scope["state"] = {PEER_STATE: pin}
            await self.app(scope, receive, send)
        return httpx.ASGITransport(app=app)

    async def test_call_limit_reservation_and_settlement_use_the_bound_epoch(self):
        async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as gateway:
            captured = []

            async def forward(request):
                data = json.loads(request.content)
                captured.append((request.method, request.url.path, data))
                result = await gateway.post(request.url.path, json=data)
                return httpx.Response(result.status_code, headers=result.headers, content=result.content)

            client = CustomerLocalChat(ssl.create_default_context())
            result = await client.invoke(subject="customer-1", epoch=8, messages=MESSAGES,
                                         transport=httpx.MockTransport(forward))
            execution_id = result["execution_id"]
            self.assertEqual(captured, [("POST", CREATE, IDENTITY),
                ("POST", f"{CREATE}/{execution_id}/invoke", {**IDENTITY, "messages": MESSAGES})])
            self.assertEqual(result["response_text"], "합성 답변")
            self.assertEqual(self.chat_registry.execution(execution_id).chat_auth_epoch, 8)
            self.assertEqual(self.atomic.table.items[(f"CHATEXEC#{execution_id}", "RESULT")]["response_text"], "합성 답변")
            self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 1)
            self.assertIsNone(self.registry.execution_status_snapshot(execution_id, "customer-1"))
            self.assertEqual(self.calls, [("llama3.1:8b", MESSAGES)])
        reserve = self.atomic.calls[-2]
        for shared in ("LIMIT#2026-11#PROVIDER#ollama", "LIMIT#2026-11#PROJECT#GLOBAL"):
            action, = [entry for entry in reserve
                       if next(iter(entry.values())).get("Key", {}).get("pk") == {"S": shared}]
            self.assertIn("ConditionCheck", action)
            self.assertEqual(self.atomic.table.items[(shared, "META")]["version"], 1)

    async def test_legacy_chat_execution_id_does_not_authorize_new_listener(self):
        async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
            created = await client.post(CREATE, json=IDENTITY)
            execution_id = created.json()["execution_id"]
            rows = self.atomic.table.items
            prior = rows.pop((f"CHATEXEC#{execution_id}", "META"))
            prior["pk"] = f"EXEC#{execution_id}"
            rows[(prior["pk"], "META")] = prior
            response = await client.post(f"{CREATE}/{execution_id}/invoke",
                                         json={**IDENTITY, "messages": MESSAGES})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["detail"], "EXECUTION_NOT_FOUND")
        self.assertEqual(prior["state"], "PENDING")
        self.assertEqual(self.calls, [])

    async def test_chat_registry_reads_only_explicit_projection_and_never_fetches_results(self):
        table = self.chat_registry.table
        with patch.object(table, "get_item", wraps=table.get_item) as get:
            async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
                created = await client.post(CREATE, json=IDENTITY)
                execution_id = created.json()["execution_id"]
                response = await client.post(f"{CREATE}/{execution_id}/invoke",
                                             json={**IDENTITY, "messages": MESSAGES})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["response_text"], "합성 답변")
            self.assertTrue(get.call_args_list)
            keys = set()
            for call in get.call_args_list:
                values = call.kwargs
                names = values["ExpressionAttributeNames"]
                self.assertEqual(set(values["ProjectionExpression"].split(", ")), set(names))
                self.assertNotIn("response_text", names.values())
                key = values["Key"]
                self.assertIn(key["sk"], {"META", "CHAT#ACTIVE"})
                keys.add(key["pk"].partition("#")[0])
            self.assertEqual(keys, {"CHATACTIVE", "CHATEXEC", "MODEL", "LIMIT"})
            before = get.call_count
            with self.assertRaises(RegistryConflict):
                self.chat_registry.execution_result(execution_id)
            self.assertEqual(get.call_count, before)
        self.assertEqual(self.atomic.table.items[(f"CHATEXEC#{execution_id}", "RESULT")]["response_text"], "합성 답변")

    async def test_rejects_unpinned_legacy_changed_epoch_and_other_routes(self):
        for pin in (None, "2" * 64):
            async with httpx.AsyncClient(transport=self.transport(pin), base_url=ORIGIN) as client:
                resp = await client.post(CREATE, json=IDENTITY, headers={"X-Peer": PIN})
                self.assertEqual(resp.status_code, 401)
        async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
            self.assertEqual((await client.post(CREATE, json={**IDENTITY, "auth_epoch": 9})).status_code, 409)
            self.assertEqual((await client.post(CREATE, json={"tenant_id": "customer-1"})).status_code, 422)
            self.assertEqual((await client.post("/internal/ai/external/preview", json=IDENTITY)).status_code, 404)
            self.assertEqual((await client.get("/docs")).status_code, 404)
            created = await client.post(CREATE, json=IDENTITY)
            path = f"{CREATE}/{created.json()['execution_id']}/invoke"
            self.assertEqual((await client.post(path, json={**IDENTITY, "prompt": "잘못된 요청"})).status_code, 422)
            self.assertEqual((await client.post(path, json={**IDENTITY, "auth_epoch": 9,
                                                           "messages": MESSAGES})).status_code, 403)
            self.atomic.auth_states["USER#customer-1"]["epoch"] = 9
            self.assertEqual((await client.post(path, json={**IDENTITY, "messages": MESSAGES})).status_code, 403)
            unrecognized = await client.post(f"{CREATE}/{uuid4()}/invoke", json={**IDENTITY, "messages": MESSAGES})
            self.assertEqual(unrecognized.status_code, 403)
            self.assertEqual(self.calls, [])
            self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 2)

    def advance_shared_limits(self):
        for key in ("LIMIT#2026-11#PROVIDER#ollama", "LIMIT#2026-11#PROJECT#GLOBAL"):
            self.atomic.table.items[(key, "META")]["version"] += 1

    async def test_concurrent_shared_limits_do_not_discard_an_already_reserved_chat_result(self):
        self.before_settlement = self.advance_shared_limits
        async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
            created = await client.post(CREATE, json=IDENTITY)
            execution_id = created.json()["execution_id"]
            response = await client.post(f"{CREATE}/{execution_id}/invoke", json={**IDENTITY, "messages": MESSAGES})
        self.assertEqual(response.json()["state"], "SUCCEEDED")
        self.assertEqual(self.atomic.table.items[(f"CHATEXEC#{execution_id}", "RESULT")]["response_text"], "합성 답변")
        self.assertNotIn(("CHATACTIVE#customer-1", f"CHATEXEC#{execution_id}"), self.atomic.table.items)
        self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 1)
        self.assertEqual(self.calls, [("llama3.1:8b", MESSAGES)])
        settlement = self.atomic.calls[-1]
        self.assertEqual(len(settlement), 5)
        self.assertNotIn(("CHATACTIVE#customer-1", "CHAT#ACTIVE"), self.atomic.table.items)
        self.assertFalse(any("LIMIT#" in str(action) for action in settlement))

    async def test_ambiguous_settlement_does_not_retry_or_return_an_unconfirmed_result(self):
        transact = self.atomic.transact_write_items
        settlement_attempts = 0

        def lose_response(*, TransactItems, ClientRequestToken):
            nonlocal settlement_attempts
            if any(action.get("Put", {}).get("Item", {}).get("sk") == {"S": "RESULT"}
                   for action in TransactItems):
                settlement_attempts += 1
                transact(TransactItems=TransactItems, ClientRequestToken=ClientRequestToken)
                raise ReadTimeoutError(endpoint_url="http://127.0.0.1")
            return transact(TransactItems=TransactItems, ClientRequestToken=ClientRequestToken)

        with patch.object(self.atomic, "transact_write_items", side_effect=lose_response):
            async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
                created = await client.post(CREATE, json=IDENTITY)
                execution_id = created.json()["execution_id"]
                response = await client.post(f"{CREATE}/{execution_id}/invoke",
                                             json={**IDENTITY, "messages": MESSAGES})
        self.assertEqual(response.json()["state"], "INDETERMINATE")
        self.assertIsNone(response.json()["response_text"])
        self.assertEqual(settlement_attempts, 1)
        self.assertEqual(self.calls, [("llama3.1:8b", MESSAGES)])
        self.assertEqual(self.chat_registry.execution_state(execution_id), "SUCCEEDED")

    async def test_revoked_epoch_after_inference_suppresses_result_and_releases_active_marker(self):
        self.change_epoch = True
        self.before_settlement = self.advance_shared_limits
        async with httpx.AsyncClient(transport=self.transport(PIN), base_url=ORIGIN) as client:
            created = await client.post(CREATE, json=IDENTITY)
            execution_id = created.json()["execution_id"]
            response = await client.post(f"{CREATE}/{execution_id}/invoke", json={**IDENTITY, "messages": MESSAGES})
        self.assertEqual(response.json()["error_code"], "ACCOUNT_UNAVAILABLE")
        self.assertIsNone(response.json()["response_text"])
        self.assertNotIn((f"CHATEXEC#{execution_id}", "RESULT"), self.atomic.table.items)
        self.assertTrue(self.chat_registry.execution_snapshot(execution_id).result_suppressed)
        self.assertNotIn(("CHATACTIVE#customer-1", f"CHATEXEC#{execution_id}"), self.atomic.table.items)
        self.assertFalse(any("LIMIT#" in str(action) for action in self.atomic.calls[-1]))

    async def test_native_tls_requires_exact_peer_leaf_and_only_exposes_chat_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            certs = certificates(Path(directory), broker_uri=CLIENT_URI)

            def config(_app, *, server_cert, server_key, broker_ca, broker_certificate, port):
                return server_config(server_cert=server_cert, server_key=server_key, client_ca=broker_ca,
                                     client_certificate=broker_certificate, host="127.0.0.1", port=port,
                                     ollama=self.ollama, service_factory=lambda _: self.service,
                                     trial_limits=lambda: (Decimal("0"), 2))

            async with listening(None, certs, server_config=config) as (origin, settings):
                self.assertEqual(settings.ssl.verify_mode, ssl.CERT_REQUIRED)
                valid = _context(CombiDeliverySettings(origin, certs["server"][0], *certs["broker"]))
                denied = _context(CombiDeliverySettings(origin, certs["server"][0], *certs["other_broker"]))
                wrong_server = _context(CombiDeliverySettings(origin, certs["other_server"][0], *certs["broker"]))
                for context in (denied, wrong_server):
                    async with httpx.AsyncClient(verify=context, base_url=origin, trust_env=False, timeout=3) as wrong:
                        with self.assertRaises(httpx.TransportError):
                            await wrong.post(CREATE, json=IDENTITY)
                self.assertIsNone(self.registry.budget("customer-1", "ollama"))
                async with httpx.AsyncClient(verify=valid, base_url=origin, trust_env=False, timeout=3) as client:
                    res = await client.post(CREATE, json=IDENTITY)
                    self.assertEqual(res.status_code, 201)
                    self.assertEqual(res.headers["cache-control"], "no-store")
                    self.assertEqual(
                        (await client.post("/internal/ai/external/preview", json=IDENTITY)).status_code, 404)
