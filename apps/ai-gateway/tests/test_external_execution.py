import unittest
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from foodtech_ai_gateway.policy import Caller, Consent, Credential, Execution, Feature, Model, Tier
from foodtech_ai_gateway.provider import ProviderFailure, ProviderResult
from foodtech_ai_gateway.registry import DynamoRegistry, RegistryConflict
from foodtech_ai_gateway.service import GatewayService
from foodtech_ai_gateway.vault import DynamoCredentialVault, VaultFailure
from test_registry import AtomicClient, MemoryResource


KEY_ARN = "arn:aws:kms:ap-southeast-2:573693340100:key/test-key"


class FakeVault:
    def __init__(self):
        self.reads = 0
        self.secret = bytearray(b"synthetic-test-key")

    def read(self, credential):
        self.reads += 1
        assert credential.vault_ref == "vault:key-1"
        return SimpleNamespace(credential_id="key-1")

    def decrypt(self, record):
        assert record.credential_id == "key-1"
        return self.secret


class FakeProvider:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = 0

    async def generate(self, provider, model_id, prompt, secret):
        self.calls += 1
        assert (provider, model_id, prompt) == ("openai", "gpt-4o-mini", "synthetic prompt")
        assert bytes(secret) == b"synthetic-test-key"
        if self.fail:
            raise ProviderFailure("PROVIDER_RATE_LIMITED")
        return ProviderResult("synthetic provider response", Decimal("0.01"), 4, 5)


class ExternalExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resource = MemoryResource()
        registry = DynamoRegistry("test-ai", "2026-11", resource=resource,
                                  client=AtomicClient(resource.table), auth_table="auth-test")
        now = datetime.now(timezone.utc)
        registry.create_model(Model("gpt-4o-mini", "openai", Tier.TIER_3, "ACTIVE",
                                    False, True, now, now))
        registry.create_credential(Credential("key-1", "tenant-a", "openai", "ACTIVE",
                                               None, "pseudo-a"), vault_ref="vault:key-1")
        registry.create_consent(Consent("consent-1", "run-1", "tenant-a", "gpt-4o-mini",
                                         "EXTERNAL_TRANSFER", "notice-v1", now,
                                         transmission_location="EXTERNAL",
                                         estimated_cost_usd=Decimal("0.05")))
        registry.create_execution(Execution("run-1", "tenant-a", Feature.GENERAL_GUIDE,
                                             "gpt-4o-mini", "key-1", "SYNTHETIC",
                                             Decimal("0.05"), external_transfer_consent_id="consent-1"))
        registry.create_limit("TENANT", "tenant-a", Decimal("1"), calls_remaining=1)
        registry.create_limit("PROVIDER", "openai", Decimal("1"))
        registry.create_limit("PROJECT", "GLOBAL", Decimal("1"))
        self.registry = registry
        self.vault = FakeVault()
        self.provider = FakeProvider()
        self.service = GatewayService(registry, vault=self.vault, provider=self.provider)
        self.caller = Caller("business-api", "tenant-a")

    async def test_external_success_persists_result_and_wipes_key_buffer(self):
        result = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual(result.state, "SUCCEEDED")
        self.assertEqual(self.registry.execution_state("run-1"), "SUCCEEDED")
        self.assertEqual(self.registry.execution_result("run-1")["response_text"],
                         "synthetic provider response")
        self.assertEqual(self.registry.budget("tenant-a", "openai").calls_remaining, 0)
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd,
                         Decimal("0.99"))
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_worker_creates_marker_and_result_without_put_item(self):
        self.registry._claim_worker = True
        self.registry.client.calls.clear()
        result = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual(result.state, "SUCCEEDED")
        self.assertEqual(self.registry.execution_result("run-1")["response_text"], "synthetic provider response")
        self.assertNotIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)
        writes = [action for transaction in self.registry.client.calls for action in transaction]
        self.assertTrue(all("Put" not in action for action in writes))
        creations = [action["Update"] for action in writes if "Update" in action
                     and action["Update"]["ConditionExpression"] == "attribute_not_exists(pk)"]
        self.assertEqual([action["Key"]["sk"]["S"] for action in creations], ["EXEC#run-1", "RESULT"])
        self.assertTrue(all(action["ReturnValuesOnConditionCheckFailure"] == "NONE" for action in creations))

    async def test_worker_reservation_does_not_replace_an_existing_marker(self):
        self.registry._claim_worker = True
        marker = ("ACTIVE#tenant-a", "EXEC#run-1")
        original = {"pk": marker[0], "sk": marker[1], "external_dispatch_authorized": True}
        self.registry.resource.table.items[marker] = original.copy()
        await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.registry.resource.table.items[marker], original)
        self.assertEqual(self.registry.execution_state("run-1"), "PENDING")
        self.assertEqual(self.registry.budget("tenant-a", "openai").calls_remaining, 1)

    def test_worker_settlement_does_not_replace_an_existing_result(self):
        self.registry._claim_worker = True
        self.assertTrue(self.service.prepare(self.caller, "run-1").allowed)
        existing = {"pk": "EXEC#run-1", "sk": "RESULT", "response_text": "existing result"}
        self.registry.resource.table.items[("EXEC#run-1", "RESULT")] = existing.copy()
        with self.assertRaises(RegistryConflict):
            self.registry.finish("run-1", succeeded=True, actual_cost_usd=Decimal("0.01"),
                                 response_text="new result")
        self.assertEqual(self.registry.resource.table.items[("EXEC#run-1", "RESULT")], existing)
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("0.95"))

    async def test_claim_expiry_during_vault_decryption_records_retry_without_dispatch(self):
        self.registry._claim_worker = True
        with patch('foodtech_ai_gateway.service.time', side_effect=[1000, 1001]):
            outcome = await self.service.execute_external(
                self.caller, 'run-1', 'synthetic prompt', expires_at=1001)

        self.assertEqual((outcome.state, outcome.error_code), ('FAILED', 'EXPIRED_RETRY_REQUIRED'))
        result = self.registry.execution_result('run-1')
        self.assertEqual((result['error_code'], result['actual_cost_usd']),
                         ('EXPIRED_RETRY_REQUIRED', Decimal("0")))
        self.assertEqual(self.registry.execution_state('run-1'), 'FAILED')
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("1"))
        self.assertNotIn('external_dispatch_authorized',
                         self.registry.resource.table.items['EXEC#run-1', 'META'])
        self.assertNotIn(('ACTIVE#tenant-a', 'EXEC#run-1'), self.registry.resource.table.items)
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_expiry_after_dispatch_authorization_preserves_reservation_without_call(self):
        with patch('foodtech_ai_gateway.service.time', side_effect=[1000, 1000, 1001]):
            result = await self.service.execute_external(self.caller, 'run-1', 'synthetic prompt', expires_at=1001)
        self.assertEqual((result.state, result.error_code), ('INDETERMINATE', 'DISPATCH_RECONCILIATION_REQUIRED'))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.registry.execution_state('run-1'), 'RESERVED')
        self.assertTrue(self.registry.resource.table.items['EXEC#run-1', 'META']['external_dispatch_authorized'])
        self.assertIsNone(self.registry.execution_result('run-1'))

    async def test_queued_execution_rechecks_epoch_after_credential_decryption(self):
        account = self.registry.client.auth_states['USER#tenant-a']
        account['epoch'] = 5
        decrypt = self.vault.decrypt

        def revoke_session(record):
            secret = decrypt(record)
            account['epoch'] = 6
            return secret

        self.vault.decrypt = revoke_session
        outcome = await self.service.execute_external(self.caller, 'run-1', 'synthetic prompt', expected_epoch=5)
        self.assertEqual((outcome.state, outcome.error_code), ('FAILED', 'EXTERNAL_DISPATCH_REJECTED'))
        self.assertEqual(self.provider.calls, 0)

    async def test_provider_failure_is_redacted_and_keeps_reservation(self):
        self.service.provider = FakeProvider(fail=True)
        result = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((result.state, result.error_code), ("FAILED", "PROVIDER_RATE_LIMITED"))
        self.assertEqual(self.registry.execution_result("run-1")["error_code"],
                         "PROVIDER_RATE_LIMITED")
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd,
                         Decimal("0.95"))
        self.assertNotIn("synthetic-test-key", str(self.registry.resource.table.items))
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_lock_during_provider_call_closes_reservation_without_result(self):
        original_generate = self.provider.generate

        async def generate(*args):
            result = await original_generate(*args)
            self.registry.client.before_commit = lambda: self.registry.client.auth_states["USER#tenant-a"].update(
                suspended=True, deletion_lock_request="synthetic-withdrawal")
            return result

        self.provider.generate = generate
        result = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((result.state, result.error_code, result.response_text), ("FAILED", "ACCOUNT_UNAVAILABLE", None))
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertEqual(self.registry.execution_state("run-1"), "FAILED")
        snapshot, payload = self.registry.execution_status_snapshot("run-1", "tenant-a")
        self.assertTrue(snapshot.result_suppressed)
        self.assertIsNone(payload)
        row = self.registry.resource.table.items[("EXEC#run-1", "META")]
        self.assertEqual(row["actual_cost_usd"], Decimal("0.01"))
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("0.99"))
        self.assertNotIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_provider_error_after_suspension_keeps_cost_without_error_record(self):
        async def generate(*_):
            self.registry.client.auth_states["USER#tenant-a"]["suspended"] = True
            raise ProviderFailure("PROVIDER_RATE_LIMITED")

        self.provider.generate = generate
        outcome = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((outcome.state, outcome.error_code), ("FAILED", "ACCOUNT_UNAVAILABLE"))
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("0.95"))

    async def test_withdrawal_lock_during_decryption_prevents_outbound_call(self):
        original = self.vault.decrypt

        def decrypt(record):
            secret = original(record)
            self.registry.client.before_commit = lambda: self.registry.client.auth_states["USER#tenant-a"].update(
                suspended=True, deletion_lock_request="synthetic-withdrawal")
            return secret

        self.vault.decrypt = decrypt
        outcome = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((outcome.state, outcome.error_code), ("FAILED", "ACCOUNT_UNAVAILABLE"))
        self.assertEqual(self.provider.calls, 0)
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertNotIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("1"))
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_credential_revocation_during_decryption_prevents_outbound_call(self):
        original = self.vault.decrypt

        def decrypt(record):
            secret = original(record)
            self.registry.client.before_commit = lambda: self.registry.resource.table.items[
                ("CREDENTIAL#key-1", "META")].update(version=2, state="REVOKED")
            return secret

        self.vault.decrypt = decrypt
        outcome = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((outcome.state, outcome.error_code), ("FAILED", "EXTERNAL_DISPATCH_REJECTED"))
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(self.registry.execution_result("run-1")["actual_cost_usd"], Decimal("0"))

    def test_outbound_authorization_can_be_claimed_only_once(self):
        execution = self.registry.execution("run-1")
        self.assertTrue(self.service.prepare(self.caller, "run-1", track_external_dispatch=True).allowed)
        self.registry.authorize_external_dispatch(execution, "openai")
        self.assertTrue(self.registry.resource.table.items[
            ("ACTIVE#tenant-a", "EXEC#run-1")]["external_dispatch_authorized"])
        with self.assertRaises(RegistryConflict):
            self.registry.authorize_external_dispatch(execution, "openai")
        with self.assertRaises(RegistryConflict):
            self.registry.finish("run-1", succeeded=False, actual_cost_usd=Decimal("0"),
                error_code="EXTERNAL_DISPATCH_REJECTED", expected_execution=execution, require_unclaimed_dispatch=True)
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")

    def _lock_withdrawal(self):
        request_id = str(uuid4())
        self.registry.client.auth_states["USER#tenant-a"].update(suspended=True, deletion_lock_request=request_id)
        row = {"status": "DELETING", "request_id": request_id}
        self.registry.client.deletion_requests["REQ#" + request_id] = row
        return {"subject": "tenant-a", "request_id": request_id, "deletion_registry_table": "deletion-registry-test"}, row

    def test_withdrawal_recovers_reservation_abandoned_before_dispatch(self):
        self.assertTrue(self.service.prepare(self.caller, "run-1", track_external_dispatch=True).allowed)
        scope, _ = self._lock_withdrawal()
        self.registry.reconcile_unstarted_external("run-1", **scope)
        self.assertEqual(self.registry.execution_state("run-1"), "FAILED")
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("1"))
        self.assertNotIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)

    def test_withdrawal_keeps_an_old_reservation_without_the_dispatch_protocol(self):
        self.assertTrue(self.service.prepare(self.caller, "run-1").allowed)
        scope, _ = self._lock_withdrawal()
        with self.assertRaises(ValueError):
            self.registry.reconcile_unstarted_external("run-1", **scope)
        self.assertIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)

    def test_withdrawal_never_refunds_an_authorized_dispatch(self):
        execution = self.registry.execution("run-1")
        self.assertTrue(self.service.prepare(self.caller, "run-1", track_external_dispatch=True).allowed)
        self.registry.authorize_external_dispatch(execution, "openai")
        scope, _ = self._lock_withdrawal()
        # A recreated active pointer without its old contents is not proof
        # that the existing execution was never authorized for dispatch.
        del self.registry.resource.table.items[("ACTIVE#tenant-a", "EXEC#run-1")]["external_dispatch_authorized"]
        with self.assertRaises(RegistryConflict):
            self.registry.reconcile_unstarted_external("run-1", **scope)
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("0.95"))
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")

    def test_recovery_checks_the_request_hold_and_original_period(self):
        self.assertTrue(self.service.prepare(self.caller, "run-1", track_external_dispatch=True).allowed)
        scope, entry = self._lock_withdrawal()
        entry["reconciliation_hold_until"] = 1000
        with self.assertRaises(RegistryConflict):
            self.registry.reconcile_unstarted_external("run-1", **scope)
        del entry["reconciliation_hold_until"]
        self.registry.period = "2026-12"
        with self.assertRaisesRegex(RegistryConflict, "different accounting period"):
            self.registry.reconcile_unstarted_external("run-1", **scope)
        self.assertIn(("ACTIVE#tenant-a", "EXEC#run-1"), self.registry.resource.table.items)

    async def test_dispatch_confirmation_loss_retains_reservation_without_sending(self):
        original = self.registry.authorize_external_dispatch

        def commit_then_lose_confirmation(execution, provider):
            original(execution, provider)
            raise TimeoutError("synthetic dispatch confirmation loss")

        self.registry.authorize_external_dispatch = commit_then_lose_confirmation
        outcome = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((outcome.state, outcome.error_code), ("INDETERMINATE", "DISPATCH_RECONCILIATION_REQUIRED"))
        self.assertTrue(self.registry.resource.table.items[
            ("ACTIVE#tenant-a", "EXEC#run-1")]["external_dispatch_authorized"])
        self.assertEqual(self.provider.calls, 0)
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))

    async def test_provider_timeout_keeps_the_call_active_for_reconciliation(self):
        calls = 0

        async def generate(*_):
            nonlocal calls
            calls += 1
            raise ProviderFailure("PROVIDER_TIMEOUT")

        self.provider.generate = generate
        outcome = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual((outcome.state, outcome.error_code), ("INDETERMINATE", "EXTERNAL_SETTLEMENT_REQUIRED"))
        self.assertEqual(self.registry.execution_state("run-1"), "RESERVED")
        self.assertIsNone(self.registry.execution_result("run-1"))
        self.assertTrue(self.registry.resource.table.items[
            ("ACTIVE#tenant-a", "EXEC#run-1")]["external_dispatch_authorized"])
        self.assertEqual(self.registry.budget("tenant-a", "openai").user_remaining_usd, Decimal("0.95"))
        self.assertEqual(bytes(self.vault.secret), b"\x00" * len(self.vault.secret))
        repeated = await self.service.execute_external(self.caller, "run-1", "synthetic prompt")
        self.assertEqual(repeated.state, "DENIED")
        self.assertEqual(calls, 1)

    async def test_wrong_tenant_denied_before_vault_access(self):
        result = await self.service.execute_external(Caller("business-api", "tenant-b"),
                                                     "run-1", "synthetic prompt")
        self.assertEqual(result.state, "DENIED")
        self.assertEqual(self.vault.reads, 0)
        self.assertEqual(self.provider.calls, 0)


class VaultBoundaryTests(unittest.TestCase):
    def test_vault_checks_owner_key_and_context_before_returning_secret(self):
        record = {"pk": "CREDENTIAL#key-1", "sk": "META", "state": "ACTIVE",
                  "credential_id": "key-1", "tenant_pseudonym": "pseudo-a",
                  "provider": "openai", "environment": "dev", "schema_version": "1",
                  "pool_version": "v1", "shard_id": "0", "key_arn": KEY_ARN,
                  "ciphertext": b"ciphertext"}

        class Table:
            def get_item(self, **_kwargs):
                return {"Item": record}

        resource = SimpleNamespace(Table=lambda name: Table())
        sdk = SimpleNamespace(decrypt=lambda **kwargs: (
            b"synthetic-test-key", SimpleNamespace(
                algorithm=__import__("foodtech_ai_gateway.vault", fromlist=["SUITE"]).SUITE,
                encryption_context=kwargs["encryption_context"])))
        keyrings = SimpleNamespace(create_aws_kms_keyring=lambda **_kwargs: object())
        vault = DynamoCredentialVault("vault-test", "dev", {KEY_ARN}, resource=resource,
                                      kms_client=object(), sdk_client=sdk,
                                      material_providers=keyrings)
        credential = Credential("key-1", "tenant-a", "openai", "ACTIVE", None,
                                "pseudo-a", "vault:key-1")
        self.assertEqual(vault.decrypt(vault.read(credential)), bytearray(b"synthetic-test-key"))
        record["tenant_pseudonym"] = "pseudo-b"
        with self.assertRaises(VaultFailure):
            vault.read(credential)
        record["tenant_pseudonym"] = "pseudo-a"
        record["key_arn"] = KEY_ARN + "-other"
        with self.assertRaises(VaultFailure):
            vault.read(credential)


if __name__ == "__main__":
    unittest.main()
