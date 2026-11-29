import unittest
from unittest.mock import Mock, patch

from foodtech_ai_gateway import claim_runtime, run_claim_worker

ACCOUNT = "000000000000"
KEY_PREFIX = f"arn:aws:kms:ap-southeast-2:{ACCOUNT}:key/"
ENVELOPE = KEY_PREFIX + "11111111-1111-1111-1111-111111111111"
MAC = KEY_PREFIX + "22222222-2222-2222-2222-222222222222"
VAULT = KEY_PREFIX + "33333333-3333-3333-3333-333333333333"
ENV = {
    "FOODTECH_EXTERNAL_EXECUTION_ENABLED": "true",
    "FOODTECH_AI_CLAIM_ENABLED": "true",
    "FOODTECH_AI_CLAIM_WORKER_ENABLED": "true",
    "FOODTECH_AI_CLAIM_TABLE": "foodtech-ai-claims-dev",
    "FOODTECH_AI_CLAIM_QUEUE_URL": f"https://sqs.ap-southeast-2.amazonaws.com/{ACCOUNT}/foodtech-ai-claims-dev",
    "FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN": ENVELOPE,
    "FOODTECH_AI_CLAIM_PSEUDONYM_KEY_ARN": MAC,
    "FOODTECH_AI_CLAIM_PSEUDONYM_KEY_VERSION": "test-v1",
    "FOODTECH_AI_CLAIM_POLICY_VERSION": "claim-v1",
    "FOODTECH_AI_CLAIM_PERFORMANCE_TARGET_SECONDS": "5",
    "FOODTECH_AI_REGISTRY_TABLE": "registry-test",
    "FOODTECH_AUTH_TABLE": "auth-test",
    "FOODTECH_CREDENTIAL_VAULT_TABLE": "vault-test",
    "FOODTECH_CREDENTIAL_KMS_KEY_ARNS": VAULT,
}


class ClaimRuntimeTests(unittest.TestCase):
    @patch.object(claim_runtime.boto3.session, "Session")
    def test_intake_mode_and_target_validate_before_aws_setup(self, session):
        self.assertIsNone(claim_runtime.intake_factory({}))
        for key, value in (
            ("FOODTECH_AI_CLAIM_PSEUDONYM_KEY_ARN", ENVELOPE),
            ("FOODTECH_EXTERNAL_EXECUTION_ENABLED", "false"),
            ("FOODTECH_AI_CLAIM_ENVELOPE_KEY_ARN", ""),
            ("FOODTECH_AI_CLAIM_QUEUE_URL", ENV["FOODTECH_AI_CLAIM_QUEUE_URL"].replace(ACCOUNT, "111111111111")),
            ("FOODTECH_AI_CLAIM_PERFORMANCE_TARGET_SECONDS", "0"),
            ("FOODTECH_STAGE", "demo"),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                claim_runtime.intake_factory({**ENV, key: value})
        session.assert_not_called()

    @patch.object(claim_runtime.boto3.session, "Session")
    def test_intake_uses_distinct_kms_key_and_scopes_pseudonym(self, session):
        registry = Mock(table_name="registry-test", auth_table="auth-test")
        registry.client.meta.region_name = claim_runtime.REGION
        registry.resource.meta.client.meta.region_name = claim_runtime.REGION
        kms, sqs = Mock(), Mock()
        session.return_value.client.side_effect = {"kms": kms, "sqs": sqs}.__getitem__
        kms.generate_mac.return_value = {"KeyId": MAC, "MacAlgorithm": "HMAC_SHA_256", "Mac": b"x" * 32}
        factory = claim_runtime.intake_factory(ENV)
        intake = factory(registry)
        self.assertIs(intake.queue.store.registry, registry)
        self.assertEqual(intake.queue.cipher.key_arn, ENVELOPE)
        self.assertEqual(intake.performance_target_seconds, 5)
        pseudonym = intake.pseudonym("owner-identity", "2026-11")
        self.assertTrue(pseudonym.startswith("psn.v1.ai_claim.2026-11.test-v1."))
        self.assertNotIn("owner-identity", pseudonym)
        message = kms.generate_mac.call_args.kwargs["Message"]
        values = [b"v1", b"ai_claim", b"2026-11", b"test-v1", b"owner-identity"]
        self.assertEqual(message, b"".join(len(value).to_bytes(4, "big") + value for value in values))
        self.assertEqual(kms.generate_mac.call_args.kwargs["KeyId"], MAC)
        kms.generate_mac.return_value["KeyId"] = ENVELOPE
        with self.assertRaises(ValueError):
            intake.pseudonym("owner-identity", "2026-11")
        registry.client.meta.region_name = "us-east-1"
        with self.assertRaises(ValueError):
            factory(registry)

    @patch.object(run_claim_worker.boto3.session, "Session")
    def test_worker_uses_existing_pipeline_and_receives_once(self, session):
        dynamodb, kms, sqs = Mock(), Mock(), Mock()
        dynamodb.meta.region_name = claim_runtime.REGION
        session.return_value.resource.return_value.meta.client.meta.region_name = claim_runtime.REGION
        session.return_value.client.side_effect = {"dynamodb": dynamodb, "kms": kms, "sqs": sqs}.__getitem__
        with self.assertRaises(ValueError):
            run_claim_worker.run_once({**ENV, "FOODTECH_AI_CLAIM_WORKER_ENABLED": "false"})
        session.assert_not_called()

        message = {"Body": "synthetic message"}
        sqs.receive_message.return_value = {"Messages": [message]}
        with patch.object(run_claim_worker, "ExternalClaimWorker") as worker:
            worker.return_value.process.return_value = "SETTLED"
            self.assertEqual(run_claim_worker.run_once(ENV), "SETTLED")
            worker.return_value.process.assert_called_once_with(message)
            arguments = worker.call_args.kwargs
            self.assertIs(arguments["queue"].store.registry, arguments["service"].registry)
            self.assertTrue(arguments["service"].registry._claim_worker)
            self.assertIs(arguments["service"].vault.kms_client, kms)
        sqs.receive_message.assert_called_once()
        self.assertEqual(sqs.receive_message.call_args.kwargs["MaxNumberOfMessages"], 1)
        self.assertEqual(sqs.receive_message.call_args.kwargs["QueueUrl"], ENV["FOODTECH_AI_CLAIM_QUEUE_URL"])
        kms.generate_mac.assert_not_called()
