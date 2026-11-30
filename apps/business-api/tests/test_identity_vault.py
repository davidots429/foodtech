import unittest
import copy
import time
from dataclasses import replace
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.stub import ANY, Stubber
from foodtech_business_api.identity_vault import IdentityVault, IdentityVaultConflict


class Client:
    def __init__(self):
        self.requests = []
        self.reads = []
        self.responses = []

    def transact_write_items(self, **kwargs):
        self.requests.append(kwargs)

    def get_item(self, **kwargs):
        assert kwargs["ConsistentRead"] is True
        self.reads.append(kwargs)
        return {"Item": self.responses.pop(0)}


class IdentityVaultTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.vault = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                                   approved_purposes=frozenset({"BILLING"}), client=self.client)
        self.subject, self.request_id = str(uuid4()), str(uuid4())
        self.prepared = self.vault.prepare(authenticated_subject=self.subject, request_id=self.request_id, expected_epoch=0)

    def items(self):
        p = self.prepared
        principal = {"pk": {"S": f"USER#{self.subject}"}, "epoch": {"N": "0"}, "vault_id": {"S": p.vault_id}}
        vault = {"pk": {"S": p.vault_id}, "sk": {"S": "META"}, "state": {"S": "ACTIVE"},
                 "revision": {"N": "1"}, "internal_user_id": {"S": p.internal_id}, "capsule_locator": {"S": p.locator},
                 "provision_request_id": {"S": p.request_id}}
        capsule = {"pk": {"S": p.locator}, "sk": {"S": "META"}, "state": {"S": "ACTIVE"}, "revision": {"N": "1"}}
        return principal, vault, capsule

    def test_random_identifiers_and_atomic_link_do_not_expose_private_values_in_auth(self):
        p = self.prepared
        self.assertNotEqual(p.internal_id, self.subject)
        self.assertNotIn(p.internal_id, repr(p))
        self.assertNotIn(p.locator, repr(p))
        self.vault.commit(authenticated_subject=self.subject, prepared=p)
        request = self.client.requests[0]
        self.assertEqual(request["ClientRequestToken"], self.request_id)
        auth, vault, capsule = request["TransactItems"]
        self.assertIn("attribute_exists(pk)", auth["Update"]["ConditionExpression"])
        self.assertEqual(auth["Update"]["ExpressionAttributeValues"][":vault"], {"S": p.vault_id})
        self.assertNotIn(p.locator, str(auth))
        self.assertNotIn(p.internal_id, str(auth))
        self.assertEqual(vault["Put"]["Item"]["internal_user_id"], {"S": p.internal_id})
        self.assertEqual(capsule["Put"]["Item"]["pk"], {"S": p.locator})

    def test_resolve_checks_owner_and_versions_without_exposing_in_repr(self):
        principal, vault, capsule = self.items()
        self.client.responses = [principal, vault, capsule, principal]
        snapshot, internal_id = self.vault.resolve_deletion(authenticated_subject=self.subject, expected_epoch=0)
        self.assertEqual(bytes(internal_id), self.prepared.internal_id.encode())
        self.assertEqual((snapshot.vault_id, snapshot.vault_revision, snapshot.capsule_revision, snapshot.auth_epoch),
                         (self.prepared.vault_id, 1, 1, 0))
        self.assertNotIn(self.prepared.locator, repr(snapshot))
        self.assertTrue(all(set(request) == {"TableName", "Key", "ConsistentRead"}
                            for request in self.client.reads))
        internal_id[:] = b"\0" * len(internal_id)

    def test_fresh_service_can_resolve_persisted_link_without_prepared_request(self):
        principal, vault, capsule = self.items()
        client = Client()
        client.responses = [principal, vault, capsule, principal]
        restarted = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                                  approved_purposes=frozenset({"BILLING"}), client=client)
        snapshot, internal_id = restarted.resolve_deletion(authenticated_subject=self.subject, expected_epoch=0)
        try:
            self.assertEqual(snapshot.vault_id, self.prepared.vault_id)
            self.assertEqual(bytes(internal_id), self.prepared.internal_id.encode())
        finally:
            internal_id[:] = b"\0" * len(internal_id)

    def test_readiness_uses_exact_projected_gets_without_session_or_capsule_payloads(self):
        boto = boto3.client("dynamodb", region_name="ap-southeast-2",
                            aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        identity = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                                 approved_purposes=frozenset({"BILLING"}), client=boto)
        principal, vault, capsule = self.items()
        auth_fields = ("pk", "epoch", "suspended", "deletion_lock_request", "withdrawal_status",
                       "withdrawal_expiry_trial_id", "synthetic_withdrawal_test", "vault_id")
        vault_fields = ("pk", "sk", "internal_user_id", "capsule_locator", "provision_request_id",
                        "state", "revision", "deletion_request_id")
        capsule_fields = ("pk", "sk", "state", "revision", "deletion_request_id")
        auth_key = {"pk": principal["pk"]}
        vault_key = {field: vault[field] for field in ("pk", "sk")}
        capsule_key = {field: capsule[field] for field in ("pk", "sk")}

        with Stubber(boto) as stub:
            for table, key, fields, response in (
                ("auth", auth_key, auth_fields, principal),
                ("auth", auth_key, auth_fields, principal),
                ("vault", vault_key, vault_fields, vault),
                ("capsule", capsule_key, capsule_fields, capsule),
                ("auth", auth_key, auth_fields, principal),
            ):
                aliases = {f"#read{index}": name for index, name in enumerate(fields)}
                stub.add_response("get_item", {"Item": response}, {
                    "TableName": table, "Key": key, "ConsistentRead": True,
                    "ProjectionExpression": ", ".join(aliases), "ExpressionAttributeNames": aliases,
                })
            self.assertIsNone(identity.ensure_linked(authenticated_subject=self.subject, expected_epoch=0))
            stub.assert_no_pending_responses()

    def test_readiness_does_not_deserialize_unexpected_private_response_values(self):
        principal, vault, capsule = self.items()
        # A malformed extra value proves the restricted reader never tries to decode it.
        extra = {"UNRECOGNIZED_TYPE": b"synthetic"}
        self.client.responses = [
            principal, {**principal, "refresh_token": extra},
            {**vault, "private_metadata": extra}, {**capsule, "encrypted_user_dek": extra},
            {**principal, "session_id": extra},
        ]
        self.assertIsNone(self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=0))
        self.assertEqual(self.client.responses, [])
        self.assertEqual(self.client.requests, [])

    def test_concurrent_or_unacknowledged_commit_recovers_the_persisted_link(self):
        principal, vault, capsule = self.items()
        errors = (ReadTimeoutError(endpoint_url="https://example.invalid"),
                  ClientError({"Error": {"Code": "TransactionCanceledException"}}, "TransactWriteItems"))
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.client.requests = []
                self.client.responses = [{k: v for k, v in principal.items() if k != "vault_id"},
                                         principal, vault, capsule, principal]

                def lose_response(**kwargs):
                    self.client.requests.append(kwargs)
                    raise error

                self.client.transact_write_items = lose_response
                self.assertIsNone(self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=0))
                self.assertEqual(len(self.client.requests), 1)
                self.assertNotEqual(self.client.requests[0]["ClientRequestToken"], self.prepared.request_id)

                client = Client()
                client.responses = [principal, principal, vault, capsule, principal]
                restarted = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                                          approved_purposes=frozenset({"BILLING"}), client=client)
                restarted.ensure_linked(authenticated_subject=self.subject, expected_epoch=0)
                self.assertEqual(client.requests, [])
                self.assertEqual(client.responses, [])

    def test_canceled_account_can_provision_without_rewriting_withdrawal_metadata(self):
        principal, vault, capsule = self.items()
        principal.update({"epoch": {"N": "2"}, "withdrawal_status": {"S": "CANCELED"}, "suspended": {"BOOL": False}})
        self.vault.prepare = lambda **_: replace(self.prepared, expected_epoch=2)
        self.client.responses = [{k: v for k, v in principal.items() if k != "vault_id"}, principal, vault, capsule,
                                 principal]
        self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=2)
        update = self.client.requests[0]["TransactItems"][0]["Update"]
        self.assertIn("#epoch = :expected", update["ConditionExpression"])
        self.assertIn("withdrawal_status = :canceled AND suspended = :no", update["ConditionExpression"])
        self.assertIn("attribute_not_exists(withdrawal_expiry_trial_id)", update["ConditionExpression"])
        self.assertEqual(update["UpdateExpression"], "SET vault_id = :vault")
        self.assertEqual(update["ExpressionAttributeValues"][":expected"], {"N": "2"})
        actions = self.client.requests[0]["TransactItems"]
        self.assertEqual([tuple(action) for action in actions], [("Update",)] * 3)
        self.assertTrue(all(action["Update"]["ReturnValuesOnConditionCheckFailure"] == "NONE" for action in actions))
        for action, expected_table, expected_item in (
                (actions[1]["Update"], "vault", vault), (actions[2]["Update"], "capsule", capsule)):
            self.assertEqual(action["TableName"], expected_table)
            self.assertEqual(action["Key"], {field: expected_item[field] for field in ("pk", "sk")})
            self.assertEqual(action["ConditionExpression"], "attribute_not_exists(pk) AND attribute_not_exists(sk)")
            names = action["ExpressionAttributeNames"]
            values = action["ExpressionAttributeValues"]
            restored = {field: values[name.replace("#", ":")] for name, field in names.items()}
            self.assertEqual(restored, {field: value for field, value in expected_item.items() if field not in ("pk", "sk")})

    def test_malformed_or_closed_link_denies_readiness_without_repair(self):
        principal, vault, capsule = self.items()
        cases = (
            [{"pk": principal["pk"]}],
            [{**principal, "withdrawal_status": {"S": "PENDING"}}],
            [{**principal, "withdrawal_status": {"S": "DELETING"}}],
            [{**principal, "withdrawal_status": {"NULL": True}}],
            [{**principal, "synthetic_withdrawal_test": {"BOOL": False}}],
            [{**principal, "withdrawal_expiry_trial_id": {"S": "test"}}],
            [{**principal, "pk": {"S": f"USER#{uuid4()}"}}],
            [principal, principal, {}],
            [principal, principal, {**vault, "provision_request_id": {"S": "invalid"}}],
            [principal, principal, vault, capsule, {**principal, "epoch": {"N": "1"}}],
        )
        for responses in cases:
            with self.subTest(responses=responses):
                self.client.responses = list(responses)
                with self.assertRaises(IdentityVaultConflict):
                    self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=0)
                self.assertEqual(self.client.requests, [])
                self.assertEqual(self.client.responses, [])

    def test_unacknowledged_commit_without_a_persisted_link_denies_readiness(self):
        principal = {"pk": {"S": f"USER#{self.subject}"}, "epoch": {"N": "0"}}
        self.client.responses = [principal, principal]

        def lose_response(**kwargs):
            self.client.requests.append(kwargs)
            raise ReadTimeoutError(endpoint_url="https://example.invalid")

        self.client.transact_write_items = lose_response
        with self.assertRaises(IdentityVaultConflict):
            self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=0)
        self.assertEqual(len(self.client.requests), 1)
        self.assertEqual(self.client.responses, [])

    def test_access_failure_propagates_without_readback(self):
        self.client.responses = [{"pk": {"S": f"USER#{self.subject}"}, "epoch": {"N": "0"}}]

        def reject(**kwargs):
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "TransactWriteItems")

        self.client.transact_write_items = reject
        with self.assertRaises(ClientError) as caught:
            self.vault.ensure_linked(authenticated_subject=self.subject, expected_epoch=0)
        self.assertEqual(caught.exception.response["Error"]["Code"], "AccessDeniedException")

    def test_owner_change_suspension_and_stale_capsule_fail_closed(self):
        principal, vault, capsule = self.items()
        cases = ([{**principal, "suspended": {"BOOL": True}}],
                 [{**principal, "suspended": {"NULL": True}}],
                 [principal, {**vault, "state": {"S": "DELETION_LOCKED"}}],
                 [principal, vault, {**capsule, "state": {"S": "DELETION_LOCKED"}}],
                 [principal, vault, capsule, {**principal, "vault_id": {"S": str(uuid4())}}],
                 [principal, vault, capsule, {**principal, "epoch": {"N": "1"}}])
        for responses in cases:
            with self.subTest(responses=len(responses)):
                self.client.responses = list(responses)
                with self.assertRaises(IdentityVaultConflict):
                    self.vault.resolve_deletion(authenticated_subject=self.subject, expected_epoch=0)

    def test_lost_response_verification_checks_the_exact_link_and_owner(self):
        principal, vault, capsule = self.items()
        self.client.responses = [principal, vault, capsule, principal, vault, principal, vault, capsule, principal]
        self.assertIsNone(self.vault.verify_committed(authenticated_subject=self.subject, prepared=self.prepared))
        self.client.responses = [principal, vault, capsule, principal, vault]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.verify_committed(authenticated_subject=self.subject,
                                        prepared=replace(self.prepared, internal_id=str(uuid4())))
        self.client.responses = [principal, vault, capsule, principal, vault]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.verify_committed(authenticated_subject=self.subject,
                                        prepared=replace(self.prepared, request_id=str(uuid4())))
        with self.assertRaises(ValueError):
            self.vault.verify_committed(authenticated_subject=str(uuid4()), prepared=self.prepared)
        self.client.responses = [{**principal, "deletion_lock_request": {"S": str(uuid4())}}]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.verify_committed(authenticated_subject=self.subject, prepared=self.prepared)

    def test_lost_response_verification_rechecks_lock_after_vault_read(self):
        principal, vault, capsule = self.items()
        locked = {**principal, 'deletion_lock_request': {'S': str(uuid4())}, 'suspended': {'BOOL': True}}
        self.client.responses = [principal, vault, capsule, principal, vault, locked]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.verify_committed(authenticated_subject=self.subject, prepared=self.prepared)
        self.client.responses = [principal, vault, capsule, principal, vault, principal,
                                 {**vault, 'revision': {'N': '2'}}, capsule, principal]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.verify_committed(authenticated_subject=self.subject, prepared=self.prepared)

    def test_prepared_action_tampering_and_owner_mismatch_fail_before_write(self):
        action = {"Put": {**self.prepared.capsule_action["Put"], "TableName": "wrong"}}
        for prepared, subject in ((replace(self.prepared, capsule_action=action), self.subject),
                                  (self.prepared, str(uuid4()))):
            with self.subTest(subject=subject), self.assertRaises(ValueError):
                self.vault.commit(authenticated_subject=subject, prepared=prepared)
        self.assertEqual(self.client.requests, [])

    def test_botocore_accepts_atomic_creation_request(self):
        client = boto3.client("dynamodb", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                              aws_secret_access_key="synthetic")
        vault = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                              approved_purposes=frozenset({"BILLING"}), client=client)
        with Stubber(client) as stubber:
            stubber.add_response("transact_write_items", {}, {"ClientRequestToken": self.request_id, "TransactItems": ANY})
            vault.commit(authenticated_subject=self.subject, prepared=self.prepared)
            stubber.assert_no_pending_responses()


    def test_indexed_deletion_uses_only_the_required_strong_projections(self):
        boto = boto3.client("dynamodb", region_name="ap-southeast-2",
                            aws_access_key_id="synthetic", aws_secret_access_key="synthetic")
        identity = IdentityVault(auth_table="auth", vault_table="vault", capsule_table="capsule",
                                 approved_purposes=frozenset({"BILLING"}), client=boto)
        principal, vault, capsule = self.items()
        requested = int(time.time()) - 604801
        principal.update({"epoch": {"N": "2"}, "suspended": {"BOOL": True},
                          "withdrawal_status": {"S": "DELETING"}, "withdrawal_request_id": {"S": self.request_id},
                          "withdrawal_requested_at": {"N": str(requested)},
                          "withdrawal_deadline": {"N": str(requested + 604800)}, "withdrawal_epoch": {"N": "1"},
                          "withdrawal_dispatch_state": {"S": "DELETING"}})
        del vault["provision_request_id"]
        auth = ("pk", "epoch", "suspended", "withdrawal_status", "withdrawal_request_id", "withdrawal_requested_at",
                "withdrawal_deadline", "withdrawal_epoch", "deletion_lock_request", "withdrawal_dispatch_state",
                "withdrawal_expiry_trial_id", "synthetic_withdrawal_test", "vault_id")
        capsule_fields = ("pk", "sk", "state", "revision", "deletion_request_id")
        vault_fields = ("pk", "sk", "internal_user_id", "capsule_locator", "state", "revision", "deletion_request_id")
        with Stubber(boto) as stub:
            for table, fields, row in (("auth", auth, principal), ("vault", vault_fields, vault),
                                       ("capsule", capsule_fields, capsule), ("auth", auth, principal)):
                keys = ("pk",) if table == "auth" else ("pk", "sk")
                names = {f"#read{index}": name for index, name in enumerate(fields)}
                stub.add_response("get_item", {"Item": row}, {
                    "TableName": table, "Key": {field: row[field] for field in keys}, "ConsistentRead": True,
                    "ProjectionExpression": ", ".join(names), "ExpressionAttributeNames": names,
                })
            snapshot, internal_id = identity.resolve_deletion(authenticated_subject=self.subject, expected_epoch=2,
                                                               withdrawal_request_id=self.request_id, indexed_only=True)
            self.assertEqual(snapshot.capsule_locator, self.prepared.locator)
            self.assertEqual(internal_id, self.prepared.internal_id.encode("ascii"))
            internal_id[:] = b"\x00" * len(internal_id)
            stub.assert_no_pending_responses()

        for changed in ({}, {"withdrawal_dispatch_state": {"S": "PENDING"}},
                        {"withdrawal_dispatch_state": {"S": "DELETING"}, "synthetic_withdrawal_test": {"BOOL": False}}):
            self.client.responses = [{k: v for k, v in principal.items() if k != "withdrawal_dispatch_state"} | changed]
            with self.subTest(changed=changed), self.assertRaises(IdentityVaultConflict):
                self.vault.resolve_deletion(authenticated_subject=self.subject, expected_epoch=2,
                                            withdrawal_request_id=self.request_id, indexed_only=True)
            self.assertEqual(self.client.responses, [])

    def test_due_withdrawal_resolves_only_the_matching_expired_request(self):
        principal, vault, capsule = self.items()
        requested = int(time.time()) - 604801
        principal.update({'epoch': {'N': '2'}, 'suspended': {'BOOL': True},
            'withdrawal_status': {'S': 'DELETING'}, 'withdrawal_request_id': {'S': self.request_id},
            'withdrawal_requested_at': {'N': str(requested)},
            'withdrawal_deadline': {'N': str(requested + 604800)}, 'withdrawal_epoch': {'N': '1'}})
        self.client.responses = [principal, vault, capsule, copy.deepcopy(principal)]
        snapshot, internal_id = self.vault.resolve_deletion(authenticated_subject=self.subject,
            expected_epoch=2, withdrawal_request_id=self.request_id)
        self.assertEqual(snapshot.withdrawal_request_id, self.request_id)
        self.assertEqual(snapshot.withdrawal_deadline, requested + 604800)
        internal_id[:] = b'\x00' * len(internal_id)
        for changes in ({'withdrawal_status': {'S': 'PENDING'}}, {'withdrawal_status': {'S': 'CANCELED'}},
                        {'withdrawal_request_id': {'S': str(uuid4())}},
                        {'withdrawal_deadline': {'N': str(int(time.time()) + 100)}}):
            self.client.responses = [{**principal, **changes}]
            with self.subTest(changes=changes), self.assertRaises(IdentityVaultConflict):
                self.vault.resolve_deletion(authenticated_subject=self.subject,
                    expected_epoch=2, withdrawal_request_id=self.request_id)
        self.client.responses = [principal]
        with self.assertRaises(IdentityVaultConflict):
            self.vault.resolve_deletion(authenticated_subject=self.subject, expected_epoch=2)


if __name__ == "__main__":
    unittest.main()
