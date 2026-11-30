"""Exercise the in-memory withdrawal pass with synthetic GSI and dispatch replies."""

from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call
from uuid import uuid4

from botocore.exceptions import ClientError, ReadTimeoutError

from foodtech_business_api.account_withdrawal import WithdrawalConflict
from foodtech_business_api.identity_vault import IdentityVaultConflict
from foodtech_business_api.withdrawal_dispatch import (
    WithdrawalDispatcher, WithdrawalDueCandidate, WithdrawalDueCursor,
)


class WithdrawalDueWorkerPassTests(unittest.TestCase):
    def setUp(self):
        table = Mock(name="auth-table")
        table.name = "auth"
        identity = SimpleNamespace(auth_table="auth", vault_table="vault", capsule_table="capsule")
        self.worker = WithdrawalDispatcher(auth_table=table, identity=identity, cipher=Mock(),
                                           deletion=identity, clock=lambda: 1_800_000_000)
        self.worker.discover_due_page = Mock()
        self.worker.step = Mock(return_value={"state": "LOCKED"})
        self.table = table

    @staticmethod
    def candidate(subject=None):
        return WithdrawalDueCandidate(subject or str(uuid4()), str(uuid4()))

    @staticmethod
    def cursor(state, label):
        return WithdrawalDueCursor("auth", state, 1_800_000_000, {
            "pk": f"USER#private-{label}", "withdrawal_dispatch_state": state,
            "withdrawal_deadline": 1_799_999_999,
        })

    @staticmethod
    def page(*candidates, blocked=0, cursor=None):
        return {"candidates": list(candidates), "blocked": blocked, "next_cursor": cursor}

    @staticmethod
    def dispatch(candidate):
        return call(subject=candidate.subject, request_id=candidate.request_id, indexed_only=True)

    def test_interleaves_states_and_deduplicates_the_exact_subject_request_pair(self):
        shared = self.candidate("opaque-subject")
        separate_request = self.candidate(shared.subject)
        latest = self.candidate()
        deleting_cursor = self.cursor("DELETING", "deleting-cursor")
        pending_cursor = self.cursor("PENDING", "pending-cursor")
        self.worker.discover_due_page.side_effect = [
            self.page(shared, cursor=deleting_cursor),
            self.page(shared, separate_request, cursor=pending_cursor),
            self.page(latest),
            self.page(latest),
        ]

        result = self.worker.dispatch_due_pass(page_size=2, max_pages_per_state=2)

        self.assertEqual(self.worker.discover_due_page.call_args_list, [
            call(state="DELETING", limit=2, cursor=None),
            call(state="PENDING", limit=2, cursor=None),
            call(state="DELETING", limit=2, cursor=deleting_cursor),
            call(state="PENDING", limit=2, cursor=pending_cursor),
        ])
        self.assertEqual(self.worker.step.call_args_list,
                         [self.dispatch(shared), self.dispatch(separate_request), self.dispatch(latest)])
        self.assertEqual(result, {"counts": {"LOCKED": 3}, "pages": 4, "truncated": False})
        self.assertNotIn(shared.subject, repr(result))
        self.assertNotIn(shared.request_id, repr(result))
        self.table.scan.assert_not_called()

    def test_empty_page_is_continued_and_bounds_report_truncated(self):
        first = self.cursor("DELETING", "first")
        remaining = self.cursor("DELETING", "next")
        candidate = self.candidate()
        self.worker.discover_due_page.side_effect = [
            self.page(cursor=first),
            self.page(),
            self.page(candidate, cursor=remaining),
        ]

        result = self.worker.dispatch_due_pass(page_size=1, max_pages_per_state=2)

        self.assertEqual(self.worker.discover_due_page.call_args_list, [
            call(state="DELETING", limit=1, cursor=None),
            call(state="PENDING", limit=1, cursor=None),
            call(state="DELETING", limit=1, cursor=first),
        ])
        self.worker.step.assert_called_once_with(subject=candidate.subject, request_id=candidate.request_id,
                                                 indexed_only=True)
        self.assertEqual(result, {"counts": {"LOCKED": 1}, "pages": 3, "truncated": True})
        self.assertNotIn("private-next", repr(result))

    def test_candidate_failures_do_not_hide_following_work_or_expose_details(self):
        candidates = [self.candidate() for _ in range(6)]
        self.worker.discover_due_page.side_effect = [
            self.page(*candidates[:4], blocked=2),
            self.page(*candidates[4:]),
        ]
        self.worker.step.side_effect = [
            WithdrawalConflict("private-state"), IdentityVaultConflict("private-vault"),
            ReadTimeoutError(endpoint_url="https://private-operation.example.invalid"),
            ClientError({"Error": {"Code": "InternalServerError", "Message": "private-sdk"}}, "TransactWriteItems"),
            {"state": "STALE"}, {"state": "LOCKED"},
        ]

        result = self.worker.dispatch_due_pass()

        self.assertEqual(self.worker.step.call_args_list, [self.dispatch(candidate) for candidate in candidates])
        self.assertEqual(result, {"counts": {"BLOCKED": 4, "RECONCILIATION_REQUIRED": 2,
                                             "STALE": 1, "LOCKED": 1}, "pages": 2, "truncated": False})
        for marker in ("private-state", "private-vault", "private-operation", "private-sdk"):
            self.assertNotIn(marker, repr(result))

    def test_discovery_sdk_failure_raises_without_reporting_completion(self):
        failure = ClientError({"Error": {"Code": "AccessDeniedException"}}, "Query")
        self.worker.discover_due_page.side_effect = [self.page(), failure]

        with self.assertRaises(ClientError) as caught:
            self.worker.dispatch_due_pass()
        self.assertIs(caught.exception, failure)
        self.worker.step.assert_not_called()
        self.assertEqual(self.worker.discover_due_page.call_count, 2)

    def test_empty_pass_has_no_zero_counts_or_continuation(self):
        self.worker.discover_due_page.side_effect = [self.page(), self.page()]
        self.assertEqual(self.worker.dispatch_due_pass(), {"counts": {}, "pages": 2, "truncated": False})
        self.worker.step.assert_not_called()

    def test_invalid_bounds_fail_before_query_or_step(self):
        for page_size, pages in ((0, 1), (101, 1), (True, 1), (1, 0), (1, 11), (1, False)):
            with self.subTest(page_size=page_size, pages=pages), self.assertRaises(ValueError):
                self.worker.dispatch_due_pass(page_size=page_size, max_pages_per_state=pages)
        self.worker.discover_due_page.assert_not_called()
        self.worker.step.assert_not_called()
