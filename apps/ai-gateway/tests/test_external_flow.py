import os
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import Mock, patch

import httpx

from foodtech_ai_gateway.claim_check import EncryptedClaim
from foodtech_ai_gateway.claim_check_queue import ClaimCheckQueue, DynamoClaimStore
from foodtech_ai_gateway.external_claim_intake import ExternalClaimIntake
from foodtech_ai_gateway.external_flow import ExternalFlow, ExternalFlowError, FIXTURE_PROMPT
from foodtech_ai_gateway.main import app
from foodtech_ai_gateway.policy import Caller, Credential, Model, Tier
from foodtech_ai_gateway.provider import ProviderResult
from foodtech_ai_gateway.registry import DynamoRegistry
from foodtech_ai_gateway.service import GatewayService
from test_registry import AtomicClient, MemoryResource


class FixtureProvider:
    def __init__(self):
        self.calls = 0

    async def generate(self, provider, model_id, prompt, secret):
        self.calls += 1
        assert (provider, model_id, prompt, bytes(secret)) == (
            "openai", "gpt-4o-mini", FIXTURE_PROMPT, b"synthetic-key")
        return ProviderResult("synthetic answer", Decimal("0.0002"), 20, 30)


class FixtureVault:
    def read(self, credential):
        assert credential.credential_id == "key-1"
        return object()

    def decrypt(self, _record):
        return bytearray(b"synthetic-key")


class ExternalFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resource = MemoryResource()
        self.registry = DynamoRegistry("registry-test", "2026-11", resource=resource,
                                       client=AtomicClient(resource.table), auth_table="auth-test")
        now = datetime.now(timezone.utc)
        self.registry.create_model(Model(
            "gpt-4o-mini", "openai", Tier.TIER_3, "ACTIVE", False, True, now, now,
            input_cost_ceiling_usd=Decimal("0.000001"),
            output_cost_ceiling_usd=Decimal("0.000001"), price_version="approved-v1"))
        self.registry.create_credential(Credential(
            "key-1", "tenant-a", "openai", "ACTIVE", None, "pseudo-a"),
            vault_ref="vault:key-1")
        self.registry.create_limit("TENANT", "tenant-a", Decimal("1"), calls_remaining=1)
        self.registry.create_limit("PROVIDER", "openai", Decimal("1"))
        self.registry.create_limit("PROJECT", "GLOBAL", Decimal("1"))
        self.provider = FixtureProvider()
        self.service = GatewayService(self.registry, vault=FixtureVault(), provider=self.provider)

    async def test_preview_consent_transaction_reservation_and_settlement(self):
        flow = ExternalFlow(self.registry)
        with self.assertRaises(ExternalFlowError):
            flow.preview("tenant-b", "gpt-4o-mini", "key-1")
        quote = flow.preview("tenant-a", "gpt-4o-mini", "key-1")
        self.assertEqual(quote["data_classification"], "SYNTHETIC")
        self.assertGreater(Decimal(quote["estimated_cost_usd"]), Decimal("0.0002"))
        with self.assertRaises(ExternalFlowError):
            flow.confirm("tenant-a", quote["quote_id"], "wrong-notice")
        execution_id = flow.confirm("tenant-a", quote["quote_id"], quote["notice_version"])
        self.assertEqual(self.registry.quote(quote["quote_id"])["state"], "USED")
        self.assertEqual(self.registry.consent(quote["quote_id"]).execution_id, execution_id)
        with self.assertRaises(ExternalFlowError):
            flow.confirm("tenant-a", quote["quote_id"], quote["notice_version"])
        outcome = await self.service.execute_external(Caller("business-api", "tenant-a"),
                                                      execution_id, FIXTURE_PROMPT)
        self.assertEqual(outcome.state, "SUCCEEDED")
        self.assertEqual(self.provider.calls, 1)
        self.assertEqual(self.registry.execution_result(execution_id)["actual_cost_usd"],
                         Decimal("0.0002"))
        self.assertEqual(self.registry.budget("tenant-a", "openai").calls_remaining, 0)
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd,
                         Decimal("0.9998"))

    async def test_gateway_retries_failed_queue_publication_without_rewriting_quote_and_claim(self):
        registry = self.registry
        registry.client.auth_states['USER#tenant-a']['epoch'] = 5
        cipher, sqs = Mock(), Mock()

        def get_item(**request):
            key = registry.client._decode(request['Key'])
            record = registry.resource.table.items.get((key['pk'], key['sk']))
            return {} if record is None else {'Item': registry._av(record)}

        registry.client.get_item = get_item
        store = DynamoClaimStore(client=registry.client, table_name='claims-test', registry=registry)
        cipher.seal.side_effect = lambda ref, *, policy_version, payload: EncryptedClaim(
            ref, policy_version, b'encrypted fixture', b'wrapped-dek')
        queue = ClaimCheckQueue(store=store, kms_cipher=cipher, sqs=sqs, queue_url='fake',
                                 clock=lambda: datetime.now(timezone.utc).timestamp())
        intake = ExternalClaimIntake(queue=queue, pseudonym=lambda *_: 'psn.synthetic.queue',
                                     performance_target_seconds=5, policy_version='queue-v1')
        sqs.send_message.side_effect = [OSError('response lost'), {'MessageId': 'fixture'}]
        quote = ExternalFlow(registry).preview('tenant-a', 'gpt-4o-mini', 'key-1')
        url = f"/internal/ai/external/quotes/{quote['quote_id']}/confirm"
        body = {'tenant_id': 'tenant-a', 'notice_version': quote['notice_version'], 'auth_epoch': 5}

        with patch.dict(os.environ, {'FOODTECH_EXTERNAL_EXECUTION_ENABLED': 'true'}), \
             patch.object(app.state, 'mtls_listener', True, create=True), \
             patch.object(app.state, 'gateway_service', self.service, create=True), \
             patch.object(app.state, 'external_claim_intake_factory', lambda _: intake, create=True):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://gateway') as client:
                response = await client.post(url, json=body)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(registry.quote(quote['quote_id'])['state'], 'USED')
                metadata = registry.resource.table.items[(f"EXEC#{quote['execution_id']}", "META")]
                claim = registry.resource.table.items[(f"CLAIM#{quote['execution_id']}", "META")]
                self.assertEqual(metadata['claim_reference']['attempt_id'], claim['attempt_id'])
                self.assertEqual(claim['encrypted_dek'], b'wrapped-dek')
                initial_txn = next(txn for txn in registry.client.calls
                                   if any(entry.get('Put', {}).get('TableName') == 'claims-test' for entry in txn))
                self.assertEqual([entry['Put']['TableName'] for entry in initial_txn if 'Put' in entry],
                                 ['registry-test', 'registry-test', 'claims-test'])
                response = await client.post(url, json=body)
                self.assertEqual(response.status_code, 202)
                self.assertEqual(response.json(), {'execution_id': quote['execution_id'], 'state': 'PENDING'})
                self.assertEqual(sqs.send_message.call_args_list[0], sqs.send_message.call_args_list[1])
                self.assertNotIn(FIXTURE_PROMPT, sqs.send_message.call_args.kwargs['MessageBody'])
                registry.client.auth_states['USER#tenant-a']['epoch'] = 6
                self.assertEqual((await client.post(url, json=body)).status_code, 503)
                self.assertEqual(sqs.send_message.call_count, 2)
                cipher.seal.assert_called_once()
                self.assertEqual(self.provider.calls, 0)

    async def test_gateway_route_is_disabled_by_default_and_uses_fixture(self):
        app.state.mtls_listener = True
        app.state.gateway_service = self.service
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url="https://gateway") as client:
                body = {"tenant_id": "tenant-a", "model_id": "gpt-4o-mini",
                        "credential_id": "key-1"}
                with patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("FOODTECH_EXTERNAL_EXECUTION_ENABLED", None)
                    self.assertEqual((await client.post(
                        "/internal/ai/external/preview", json=body)).status_code, 503)
                with patch.dict(os.environ, {"FOODTECH_EXTERNAL_EXECUTION_ENABLED": "true"}):
                    response = await client.post("/internal/ai/external/preview", json=body)
                    self.assertEqual(response.status_code, 201)
                    quote = response.json()
                    refused = await client.post(
                        f"/internal/ai/executions/{quote['execution_id']}/invoke",
                        json={"tenant_id": "tenant-a", "prompt": "untrusted user text"})
                    self.assertEqual(refused.status_code, 403)
                    self.assertEqual(self.provider.calls, 0)
                    confirmed = await client.post(
                        f"/internal/ai/external/quotes/{quote['quote_id']}/confirm",
                        json={"tenant_id": "tenant-a", "notice_version": quote["notice_version"]})
                    self.assertEqual(confirmed.status_code, 200)
                    self.assertEqual(confirmed.json()["state"], "SUCCEEDED")
                    status = await client.get(
                        f"/internal/ai/executions/{quote['execution_id']}/status",
                        params={"tenant_id": "tenant-a"})
                    self.assertEqual(status.json()["actual_cost_usd"], "0.0002")
                    other = await client.get(
                        f"/internal/ai/executions/{quote['execution_id']}/status",
                        params={"tenant_id": "tenant-b"})
                    self.assertEqual(other.status_code, 404)
        finally:
            del app.state.mtls_listener
            del app.state.gateway_service

    async def test_quote_change_before_atomic_confirmation_leaves_no_consent_or_execution(self):
        flow = ExternalFlow(self.registry)
        quote = flow.preview("tenant-a", "gpt-4o-mini", "key-1")
        def race():
            item = self.registry.resource.table.items[(f"QUOTE#{quote['quote_id']}", "META")]
            item["state"] = "USED"
            item["version"] += 1
        self.registry.client.before_commit = race
        with self.assertRaises(ExternalFlowError):
            flow.confirm("tenant-a", quote["quote_id"], quote["notice_version"])
        self.assertIsNone(self.registry.execution(quote["execution_id"]))
        self.assertIsNone(self.registry.consent(quote["quote_id"]))
        self.assertEqual(self.provider.calls, 0)

    async def test_price_version_change_invalidates_quote(self):
        flow = ExternalFlow(self.registry)
        quote = flow.preview("tenant-a", "gpt-4o-mini", "key-1")
        item = self.registry.resource.table.items[("MODEL#gpt-4o-mini", "META")]
        item["price_version"] = "approved-v2"
        item["version"] += 1
        with self.assertRaises(ExternalFlowError) as caught:
            flow.confirm("tenant-a", quote["quote_id"], quote["notice_version"])
        self.assertEqual(caught.exception.code, "QUOTE_CONFIGURATION_CHANGED")
        self.assertEqual(self.registry.quote(quote["quote_id"])["state"], "OPEN")


if __name__ == "__main__":
    unittest.main()
