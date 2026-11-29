import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from botocore.exceptions import BotoCoreError
from botocore.session import get_session
from botocore.validate import validate_parameters

from foodtech_ai_gateway.ollama import OllamaResult
from foodtech_ai_gateway.policy import Caller, Execution, Feature, Model, Tier
from foodtech_ai_gateway.registry import DynamoRegistry, RegistryConflict
from foodtech_ai_gateway.service import GatewayService
from test_registry import AtomicClient, MemoryResource


class CustomerChatRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        resource = MemoryResource()
        self.resource = resource
        self.atomic = AtomicClient(resource.table)
        self.rows = resource.table.items
        self.atomic.auth_states["USER#customer-1"] = {"epoch": 8}
        self.atomic.auth_states["USER#customer-2"] = {"epoch": 2}
        self.registry = DynamoRegistry("test-ai", "2026-11", resource=resource, client=self.atomic,
                                       auth_table="auth-test", local_models={"llama3.1:8b"}, customer_chat_only=True)
        self.service = GatewayService(self.registry)
        now = datetime.now(timezone.utc)
        self.registry.create_model(Model("llama3.1:8b", "ollama", Tier.TIER_3, "ACTIVE", True, True, now, now))
        for scope, subject in (("PROVIDER", "ollama"), ("PROJECT", "GLOBAL")):
            self.registry.create_limit(scope, subject, Decimal("0"))
        self.registry.ensure_trial_tenant_limit("customer-1", Decimal("0"), 3, expected_epoch=8)
        self.pointer_key = ("CHATACTIVE#customer-1", "CHAT#ACTIVE")

    def create(self, epoch):
        execution = Execution(str(uuid4()), "customer-1", Feature.GENERAL_GUIDE,
                              "llama3.1:8b", None, "CUSTOMER", Decimal("0"), chat_auth_epoch=epoch)
        self.registry.create_execution(execution)
        return execution.execution_id

    def reserve(self, execution_id, epoch):
        return self.service.prepare(Caller("business-api", "customer-1"), execution_id,
                                    chat_auth_epoch=epoch)

    def test_recovery_after_epoch_renewal_keeps_call_charge_and_suppresses_result(self):
        first = self.create(8)
        self.assertTrue(self.reserve(first, 8).allowed)
        stale_marker = ("CHATACTIVE#customer-1", f"CHATEXEC#{first}")
        self.assertFalse(self.registry.recover_customer_chat("customer-1", 8))
        self.assertIn(stale_marker, self.rows)
        self.assertTrue(self.registry.recover_customer_chat("customer-2", 2))
        self.assertIn(stale_marker, self.rows)
        self.rows[self.pointer_key]["chat_recover_after"] = 1
        self.atomic.auth_states["USER#customer-1"]["epoch"] = 9
        with self.assertRaises(RegistryConflict):
            self.registry.recover_customer_chat("customer-1", 8)
        self.assertIn(stale_marker, self.rows)
        self.assertTrue(self.registry.recover_customer_chat("customer-1", 9))
        request = self.atomic.calls[-1]
        operation = get_session().get_service_model("dynamodb").operation_model("TransactWriteItems")
        validate_parameters({"TransactItems": request}, operation.input_shape)
        self.assertEqual([next(iter(action)) for action in request], ["Update", "Delete", "Delete", "ConditionCheck"])
        self.assertNotIn(stale_marker, self.rows)
        self.assertNotIn(self.pointer_key, self.rows)
        self.assertEqual(self.registry.execution_state(first), "FAILED")
        self.assertTrue(self.registry.execution_snapshot(first).result_suppressed)
        self.assertNotIn((f"CHATEXEC#{first}", "RESULT"), self.rows)
        self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 2)
        with self.assertRaises(RegistryConflict):
            self.registry.finish(first, succeeded=True, actual_cost_usd=Decimal("0"),
                                 chat_auth_epoch=8, response_text="늦은 응답")

    def test_fresh_or_replaced_pointer_cannot_be_deleted_or_charge_second_call(self):
        first, second = self.create(8), self.create(8)
        self.assertTrue(self.reserve(first, 8).allowed)
        self.assertFalse(self.reserve(second, 8).allowed)
        self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 2)
        self.rows[self.pointer_key]["chat_recover_after"] = 1
        self.atomic.before_commit = lambda: self.rows[self.pointer_key].update(chat_recover_after=2)
        with self.assertRaises(RegistryConflict):
            self.registry.recover_customer_chat("customer-1", 8)
        self.assertEqual(self.registry.execution_state(first), "RESERVED")
        self.assertEqual(self.rows[self.pointer_key]["chat_recover_after"], 2)

    async def test_next_invoke_releases_stranded_reservation_before_its_only_model_call(self):
        first = self.create(8)
        calls = []

        class Ollama:
            async def chat(self, model, messages):
                calls.append((model, messages))
                return OllamaResult("합성 답변", None, None)

        caller = Caller("business-api", "customer-1")
        prior_messages = [{"role": "user", "content": "중단 전 합성 질문"}]
        with patch.object(self.registry, "finish", side_effect=BotoCoreError()):
            lost = await self.service.execute_local(caller, first, None, Ollama(),
                                                    messages=prior_messages, chat_auth_epoch=8)
        self.assertEqual(lost.state, "INDETERMINATE")
        self.assertIsNone(lost.response_text)
        self.rows[self.pointer_key]["chat_recover_after"] = 1

        registry = DynamoRegistry("test-ai", "2026-11", resource=self.resource, client=self.atomic,
                                  auth_table="auth-test", local_models={"llama3.1:8b"}, customer_chat_only=True)
        second = self.create(8)
        messages = [{"role": "user", "content": "재시작 후 합성 질문"}]
        outcome = await GatewayService(registry).execute_local(caller, second, None, Ollama(),
                                                   messages=messages, chat_auth_epoch=8)
        self.assertEqual(outcome.state, "SUCCEEDED")
        self.assertEqual(calls, [("llama3.1:8b", prior_messages), ("llama3.1:8b", messages)])
        self.assertEqual(self.registry.execution_state(first), "FAILED")
        self.assertEqual(self.registry.execution_state(second), "SUCCEEDED")
        self.assertNotIn(self.pointer_key, self.rows)
        self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 1)

    async def test_task_stalled_during_reservation_does_not_start_model(self):
        execution_id = self.create(8)
        with patch("foodtech_ai_gateway.service.monotonic", side_effect=[10, 101]):
            outcome = await self.service.execute_local(
                Caller("business-api", "customer-1"), execution_id, None, None,
                messages=[{"role": "user", "content": "시간 초과 테스트"}], chat_auth_epoch=8)
        self.assertEqual((outcome.state, outcome.error_code), ("FAILED", "OLLAMA_TIMEOUT"))
        self.assertNotIn(self.pointer_key, self.rows)

    def test_withdrawal_recovery_requires_exact_expired_target_and_both_current_fences(self):
        execution_id = self.create(8)
        self.assertTrue(self.reserve(execution_id, 8).allowed)
        request_id = str(uuid4())
        principal = self.atomic.auth_states["USER#customer-1"]
        principal.update(epoch=9, suspended=True, deletion_lock_request=request_id,
                         withdrawal_request_id=request_id, withdrawal_status="DELETING")
        withdrawal = {"status": "DELETING", "request_id": request_id}
        self.atomic.deletion_requests[f"REQ#{request_id}"] = withdrawal
        scope = {"subject": "customer-1", "request_id": request_id,
                 "deletion_registry_table": "deletion-registry-test", "expected_locked_epoch": 9}
        recover = self.registry.reconcile_withdrawn_customer_chat
        self.assertFalse(recover(execution_id, **scope))
        self.rows[self.pointer_key]["chat_recover_after"] = 1
        self.assertFalse(recover(str(uuid4()), **scope))
        self.assertFalse(recover(execution_id, **{**scope, "subject": "customer-2"}))
        with self.assertRaises(RegistryConflict):
            recover(execution_id, **{**scope, "expected_locked_epoch": 8})
        with self.assertRaises(RegistryConflict):
            recover(execution_id, **{**scope, "request_id": str(uuid4())})
        withdrawal["reconciliation_hold_until"] = 1
        with self.assertRaises(RegistryConflict):
            recover(execution_id, **scope)
        del withdrawal["reconciliation_hold_until"]
        withdrawal["status"] = "COMPLETE"
        with self.assertRaises(RegistryConflict):
            recover(execution_id, **scope)
        withdrawal["status"] = "DELETING"
        self.assertEqual(self.registry.execution_state(execution_id), "RESERVED")
        self.assertTrue(recover(execution_id, **scope))
        self.assertEqual(self.registry.execution_state(execution_id), "FAILED")
        self.assertNotIn((f"CHATEXEC#{execution_id}", "RESULT"), self.rows)
        self.assertNotIn(("CHATACTIVE#customer-1", f"CHATEXEC#{execution_id}"), self.rows)
        self.assertNotIn(self.pointer_key, self.rows)
        self.assertEqual(self.registry.budget("customer-1", "ollama").calls_remaining, 2)
        self.assertFalse(recover(execution_id, **scope))

    def test_withdrawal_recovery_cannot_guess_legacy_marker_deadline(self):
        execution_id = self.create(8)
        self.assertTrue(self.reserve(execution_id, 8).allowed)
        del self.rows[self.pointer_key]
        request_id = str(uuid4())
        self.assertFalse(self.registry.reconcile_withdrawn_customer_chat(execution_id,
            subject="customer-1", request_id=request_id, deletion_registry_table="deletion-registry-test",
            expected_locked_epoch=9))
        self.assertEqual(self.registry.execution_state(execution_id), "RESERVED")
        self.assertIn(("CHATACTIVE#customer-1", f"CHATEXEC#{execution_id}"), self.rows)
