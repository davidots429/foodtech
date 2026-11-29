"""Exercise the reviewed initialization path without calling AWS."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import sys
from tempfile import TemporaryDirectory
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from botocore.exceptions import ReadTimeoutError

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "infra" / "scripts"), *sys.path]):
    import ai_claim_intake_tls_initialize as claim
    import credential_registration_tls_initialize as registration
    import customer_chat_tls_initialize as chat
    import paired_tls_initialize as tool
    from private_rest_initialize import canonical_hash


class PairInitializationCases:
    def setUp(self):
        self.request_id = str(uuid4())
        self.plan = {
            "request_id": self.request_id, "template_sha256": "a" * 64,
            "stores": {role: {
                "arn": f"arn:aws:secretsmanager:{tool.REGION}:{tool.ACCOUNT}:secret:{name}-A1b2c3",
                "key": f"arn:aws:kms:{tool.REGION}:{tool.ACCOUNT}:key/{uuid4()}",
            } for role, _, name in self.pair.stores},
        }
        self.stages = ["AWSCURRENT", self.pair.candidate_prefix + self.request_id]
        self.progress = {"attempted_secret_writes": 0, "acknowledged_secret_writes": 0, "observed_secret_versions": 0}
        self.targets = {store.arn: store for store in tool.reviewed_plan(self.plan, self.pair)}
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
            result = tool.initialize(self.sdk, self.plan, self.progress, self.pair, apply=apply)
            self.assertEqual(stack.call_args.args[1:3], (self.pair.stack, self.plan["template_sha256"]))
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
        self.assertEqual(self.client.put_secret_value.call_count, len(self.targets))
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
        self.assertEqual(self.client.put_secret_value.call_count, len(self.targets))
        self.assertEqual(self.client.get_secret_value.call_count, len(self.targets) + 1)

    def test_retry_before_write_preserves_exact_candidate_and_version(self):
        def temporary_failure(**kwargs):
            if self.client.put_secret_value.call_count == 1:
                raise ReadTimeoutError(endpoint_url="https://synthetic.fixture")
            return self.put(**kwargs)

        self.client.put_secret_value.side_effect = temporary_failure
        self.assertEqual(self.initialize(apply=True)["mode"], "verified")
        outcomes = self.client.put_secret_value.call_args_list
        self.assertEqual(len(outcomes), len(self.targets) + 1)
        self.assertEqual(outcomes[0].kwargs, outcomes[1].kwargs)

    def test_process_restart_with_partial_material_does_not_overwrite(self):
        self.versions[next(iter(self.targets))] = {}
        with self.assertRaisesRegex(ValueError, "partial TLS registration requires separate reconciliation"):
            self.initialize(apply=True)
        self.client.put_secret_value.assert_not_called()
        self.client.get_secret_value.assert_not_called()


class ClaimTlsInitializationTests(PairInitializationCases, unittest.TestCase):
    pair = claim.PAIR


class RegistrationTlsInitializationTests(PairInitializationCases, unittest.TestCase):
    pair = registration.PAIR

    def test_registration_targets_are_bound_to_the_development_tls_stack(self):
        self.assertEqual(self.pair.stack, "FoodtechCredentialRegistrationTls-dev")
        self.assertEqual([(target.role, target.prefix, target.name) for target in self.targets.values()], [
            ("registration", "Registration", "foodtech/credential-registration-dev/tls"),
            ("customer-core", "CustomerCore", "foodtech/customer-core-registration-dev/tls"),
        ])
        for misplaced in ("foodtech/ai-claim-intake-dev/tls", "foodtech/customer-core-registration-dev/tls"):
            with self.subTest(secret=misplaced), self.assertRaises(ValueError):
                stores = {**self.plan["stores"], "registration": {
                    **self.plan["stores"]["registration"],
                    "arn": f"arn:aws:secretsmanager:{tool.REGION}:{tool.ACCOUNT}:secret:{misplaced}-A1b2c3",
                }}
                tool.reviewed_plan({**self.plan, "stores": stores}, self.pair)
        other_account = self.plan["stores"]["registration"]["arn"].replace(tool.ACCOUNT, "123456789012")
        stores = {**self.plan["stores"], "registration": {**self.plan["stores"]["registration"], "arn": other_account}}
        with self.assertRaises(ValueError):
            tool.reviewed_plan({**self.plan, "stores": stores}, self.pair)

    def test_registers_only_the_known_fields_and_returns_metadata(self):
        result = self.initialize(apply=True)
        server, client = self.versions.values()
        self.assertEqual(set(server), {"server_cert_pem", "server_key_pem", "business_ca_pem"})
        self.assertEqual(set(client), {"server_cert_pem", "client_cert_pem", "client_key_pem"})
        self.assertEqual(server["server_cert_pem"], client["server_cert_pem"])
        self.assertEqual(set(result), {
            "mode", "request_id", "recovered_existing", "expires_at", "leaf_fingerprints_sha256",
        })
        self.assertNotIn("BEGIN", json.dumps(result))

    def test_cli_defaults_to_inspection_and_redacts_failures(self):
        output, error = StringIO(), StringIO()
        with TemporaryDirectory() as directory, redirect_stdout(output), redirect_stderr(error):
            plan_path = Path(directory) / "reviewed.json"
            plan_path.write_text(json.dumps(self.plan))
            arguments = ["--reviewed-plan", str(plan_path)]
            with patch.object(tool, "verify_operator_environment"), patch.object(tool, "VerifiedOperator",
                    return_value=self.sdk), patch.object(tool, "initialize") as run:
                run.return_value = {"mode": "inspect", "values_read": False}
                self.assertEqual(registration.main(arguments), 0)
                self.assertFalse(run.call_args.kwargs["apply"])

                run.side_effect = ValueError("synthetic detail that must never appear")
                self.assertEqual(registration.main([*arguments, "--apply"]), 1)
                self.assertTrue(run.call_args.kwargs["apply"])
        self.assertEqual(json.loads(output.getvalue()), {"mode": "inspect", "values_read": False})
        self.assertNotIn("synthetic detail", error.getvalue())
        self.assertEqual(json.loads(error.getvalue())["failure_type"], "ValueError")


class CustomerChatTlsInitializationTests(PairInitializationCases, unittest.TestCase):
    pair = chat.PAIR

    def test_all_four_names_and_keys_are_bound_to_the_reviewed_stack(self):
        self.assertEqual(self.pair.stack, "FoodtechCustomerChatTls-dev")
        roles = list(self.plan["stores"])
        self.assertEqual(roles, ["customer-core", "gateway", "gateway-inference", "inference"])
        certificate = self.plan["stores"][roles[0]]
        for replacement in ({"key": certificate["key"]}, {"arn": certificate["arn"]}):
            stores = {**self.plan["stores"], roles[-1]: {**self.plan["stores"][roles[-1]], **replacement}}
            with self.assertRaises(ValueError):
                tool.reviewed_plan({**self.plan, "stores": stores}, self.pair)

    def test_stack_readback_binds_all_four_registered_destinations(self):
        stack_name = self.pair.stack
        targets = list(self.targets.values())
        template = {"Resources": {}}
        digest = canonical_hash(template)
        stack = {"StackName": stack_name, "StackStatus": "CREATE_COMPLETE", "EnableTerminationProtection": True,
                 "StackId": f"arn:aws:cloudformation:{tool.REGION}:{tool.ACCOUNT}:stack/{stack_name}/{uuid4()}",
                 "Tags": [{"Key": "Project", "Value": "foodtech"}, {"Key": "Environment", "Value": "dev"}],
                 "Outputs": [{"OutputKey": target.prefix + suffix, "OutputValue": value}
                             for target in targets for suffix, value in (
                                 ("TlsBundleArn", target.arn), ("TlsKeyArn", target.key))]}
        resources = [{"LogicalResourceId": target.prefix + suffix, "PhysicalResourceId": value,
                      "ResourceType": kind, "ResourceStatus": "CREATE_COMPLETE"} for target in targets
                     for suffix, value, kind in (
                         ("TlsBundle", target.arn, "AWS::SecretsManager::Secret"),
                         ("TlsKey", target.key.rsplit("/", 1)[1], "AWS::KMS::Key"))]
        self.client.describe_stacks.return_value = {"Stacks": [stack]}
        self.client.get_template.return_value = {"TemplateBody": template}
        self.client.describe_stack_resources.return_value = {"StackResources": resources}
        tool._verify_stack(self.client, stack_name, digest, targets)
        resources[-1]["PhysicalResourceId"] = resources[1]["PhysicalResourceId"]
        with self.assertRaisesRegex(ValueError, "ownership differs"):
            tool._verify_stack(self.client, stack_name, digest, targets)

    def test_partially_initialized_chat_can_be_inspected_without_values(self):
        for arn in list(self.targets)[:2]:
            self.versions[arn] = {}
        result = self.initialize(apply=False)
        self.assertEqual(result["matching_versions"], 2)
        self.assertFalse(result["values_read"])
        with self.assertRaisesRegex(ValueError, "partial TLS registration"):
            self.initialize(apply=True)
        self.client.put_secret_value.assert_not_called()
        self.client.get_secret_value.assert_not_called()


if __name__ == "__main__":
    unittest.main()
