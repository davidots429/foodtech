import unittest
from unittest.mock import Mock

from botocore.exceptions import ClientError

from foodtech_ai_gateway.claim_check import EXPIRY_BUCKETS
from foodtech_ai_gateway.claim_expiry_sweep import sweep_expired_claims


class ClaimExpirySweepTests(unittest.TestCase):
    def test_reads_only_due_metadata_and_protects_against_a_stale_index(self):
        client = Mock()
        item = {
            "pk": {"S": "CLAIM#00000000-0000-0000-0000-000000000000"},
            "sk": {"S": "META"},
            "attempt_id": {"S": "00000000-0000-0000-0000-000000000010"},
            "tenant_pseudonym": {"S": "psn.fixture"},
            "expires_at": {"N": "100"},
        }
        replacement = {**item, "pk": {"S": "CLAIM#00000000-0000-0000-0000-000000000008"}}
        bad = {**item, "expires_at": {"N": "101"}}
        client.query.side_effect = [
            {"Items": [item, replacement, bad], "LastEvaluatedKey": {"pk": item["pk"]}},
            {"Items": [item]},
            *[{} for _ in range(len(EXPIRY_BUCKETS) - 2)],
        ]
        client.delete_item.side_effect = [{}, ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException"}}, "DeleteItem")]
        report = sweep_expired_claims(client, table_name="claims", now=100)
        self.assertEqual((report.checked, report.purge_confirmed, report.invalid, report.changed, report.more_buckets),
                         (4, 1, 2, 1, 1))
        self.assertEqual(client.query.call_count, 8)
        for call in client.query.call_args_list:
            self.assertEqual(call.kwargs["IndexName"], "claim-expiry")
            self.assertIn("expires_at <= :now", call.kwargs["KeyConditionExpression"])
            self.assertNotIn("encrypted", call.kwargs["ProjectionExpression"])
            self.assertEqual(call.kwargs["Limit"], 25)
        delete = client.delete_item.call_args_list[0].kwargs
        self.assertIn("expires_at <= :cutoff", delete["ConditionExpression"])
        self.assertEqual(delete["ExpressionAttributeValues"][":attempt"], item["attempt_id"])
        self.assertEqual(delete["ReturnValues"], "NONE")
        self.assertEqual(delete["ReturnValuesOnConditionCheckFailure"], "NONE")
        client.scan.assert_not_called()
        client.get_item.assert_not_called()

    def test_rejects_unvalidated_clock(self):
        client = Mock()
        with self.assertRaises(ValueError):
            sweep_expired_claims(client, table_name="claims", now=True)
        client.query.assert_not_called()
