"""Exercise the reviewed initialization path without calling AWS."""
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from botocore.exceptions import ReadTimeoutError

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "infra" / "scripts"), *sys.path]):
    import ai_claim_intake_tls_initialize as tool


class ClaimTlsInitializationTests(unittest.TestCase):
    def setUp(self):
        self.request_id = str(uuid4())
        self.plan = {
            "request_id": self.request_id, "template_sha256": "a" * 64,
            "stores": {role: {
                "arn": f"arn:aws:secretsmanager:{tool.REGION}:{tool.ACCOUNT}:secret:{name}-A1b2c3",
                "key": f"arn:aws:kms:{tool.REGION}:{tool.ACCOUNT}:key/{uuid4()}",
            } for role, _, name in tool.STORES},
        }
        self.stages = ["AWSCURRENT", "foodtech-claim-intake-trial-" + self.request_id]
        self.progress = {"attempted_secret_writes": 0, "acknowledged_secret_writes": 0, "observed_secret_versions": 0}
        self.targets = {store.arn: store for store in tool.reviewed_plan(self.plan)}
        self.versions = {}
        self.sdk, self.client = Mock(), Mock()
        self.sdk.client.return_value = self.client
        self.client.get_resource_policy.return_value = {}
        self.client.put_secret_value.side_effect = self.put
        self.client.get_secret_value.side_effect = self.get

    def put(self, *, SecretId, ClientRequestToken, SecretString, VersionStages):
        self.assertEqual(ClientRequestToken, self.request_id)
        self.assertEqual(VersionStages, self.stages[1:])
        self.assertNotIn(SecretId, self.versions)
        self.versions[SecretId] = json.loads(SecretString)
        return {"ARN": SecretId, "Name": self.targets[SecretId].name,
                "VersionId": ClientRequestToken, "VersionStages": self.stages}

    def get(self, *, SecretId, VersionId):
        return {"ARN": SecretId, "Name": self.targets[SecretId].name,
                "VersionId": VersionId, "VersionStages": self.stages,
                "SecretString": json.dumps(self.versions[SecretId])}

    def initialize(self, *, apply):
        def verify(sm, kms, store, token, progress, **kwargs):
            self.assertEqual(token, self.request_id)
            self.assertEqual(list(kwargs["required_stages"]), self.stages)
            return store.arn in self.versions

        with patch.object(tool, "_verify_stack") as stack, patch.object(tool, "verify_store", side_effect=verify):
            result = tool.initialize(self.sdk, self.plan, self.progress, apply=apply)
            self.assertEqual(stack.call_args.args[1:3], (tool.STACK, self.plan["template_sha256"]))
            return result

    def test_inspection_never_reads_payload_or_writes(self):
        result = self.initialize(apply=False)
        self.assertFalse(result["values_read"])
        self.assertEqual(result["matching_versions"], 0)
        self.client.get_secret_value.assert_not_called()
        self.client.put_secret_value.assert_not_called()

    def test_first_apply_and_complete_resume_use_one_version_and_no_overwrite(self):
        first = self.initialize(apply=True)
        second = self.initialize(apply=True)
        self.assertFalse(first["recovered_existing"])
        self.assertTrue(second["recovered_existing"])
        self.assertEqual(first["leaf_fingerprints_sha256"], second["leaf_fingerprints_sha256"])
        self.assertEqual(self.client.put_secret_value.call_count, 2)
        self.assertNotIn("PRIVATE KEY", repr(first))

    def test_lost_success_response_is_read_back_without_regeneration(self):
        def lost_response(**kwargs):
            receipt = self.put(**kwargs)
            if self.client.put_secret_value.call_count == 1:
                raise ReadTimeoutError(endpoint_url="https://synthetic.fixture")
            return receipt

        self.client.put_secret_value.side_effect = lost_response
        result = self.initialize(apply=True)
        self.assertEqual(result["mode"], "verified")
        self.assertEqual(self.client.put_secret_value.call_count, 2)
        self.assertEqual(self.client.get_secret_value.call_count, 3)

    def test_retry_before_write_preserves_exact_candidate_and_version(self):
        def temporary_failure(**kwargs):
            if self.client.put_secret_value.call_count == 1:
                raise ReadTimeoutError(endpoint_url="https://synthetic.fixture")
            return self.put(**kwargs)

        self.client.put_secret_value.side_effect = temporary_failure
        self.assertEqual(self.initialize(apply=True)["mode"], "verified")
        outcomes = self.client.put_secret_value.call_args_list
        self.assertEqual(len(outcomes), 3)
        self.assertEqual(outcomes[0].kwargs, outcomes[1].kwargs)

    def test_process_restart_with_partial_material_does_not_overwrite(self):
        self.versions[next(iter(self.targets))] = {}
        with self.assertRaisesRegex(ValueError, "partial TLS registration requires separate reconciliation"):
            self.initialize(apply=True)
        self.client.put_secret_value.assert_not_called()
        self.client.get_secret_value.assert_not_called()


if __name__ == "__main__":
    unittest.main()
