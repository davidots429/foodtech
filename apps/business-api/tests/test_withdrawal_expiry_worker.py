import contextlib
import io
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from foodtech_business_api import withdrawal_expiry_worker as worker


class WithdrawalExpiryWorkerTests(unittest.TestCase):
    def setUp(self):
        self.subject, self.request, self.vault = (str(uuid4()) for _ in range(3))
        self.capsule = 'A' * 43
        self.role_id = 'AROA' + 'D' * 17
        self.key = f'arn:aws:kms:{worker.REGION}:{worker.ACCOUNT}:key/{uuid4()}'
        self.environment = dict(AWS_EXECUTION_ENV='AWS_ECS_FARGATE', AWS_REGION=worker.REGION,
                                FOODTECH_STAGE='dev')
        self.environment.update({worker.PREFIX + field: value for field, value in {
            'ENABLED': 'true', 'SUBJECT': self.subject, 'REQUEST_ID': self.request,
            'VAULT_ID': self.vault, 'CAPSULE_LOCATOR': self.capsule,
            'LOCATOR_KEY_ARN': self.key, 'ROLE_ARN': worker.ROLE_ARN, 'ROLE_ID': self.role_id,
        }.items()})

    def execute(self, environment):
        stdout, stderr = io.StringIO(), io.StringIO()
        with (patch.dict(os.environ, environment, clear=True),
              contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr)):
            result = worker.main()
        return result, stdout.getvalue(), stderr.getvalue()

    def test_disabled_and_out_of_scope_stop_before_sdk(self):
        alternatives = ({}, {**self.environment, 'AWS_REGION': 'us-east-1'},
                        {**self.environment, worker.PREFIX + 'ROLE_ARN': 'other-role'},
                        {**self.environment, worker.PREFIX + 'SUBJECT': 'not-a-uuid'})
        with patch.object(worker.boto3, 'Session') as factory:
            for environment in alternatives:
                with self.subTest(environment=environment):
                    result, stdout, stderr = self.execute(environment)
                    self.assertEqual((result, stdout), (2, ''))
                    self.assertNotIn(self.subject, stderr)
            factory.assert_not_called()

    def test_exactly_one_step_has_only_redacted_status(self):
        with patch.object(worker, '_dispatcher') as create:
            create.return_value.step.return_value = {'state': 'LOCKED', 'secret': self.capsule}
            result, stdout, stderr = self.execute(self.environment)
            self.assertEqual((result, stderr), (0, ''))
            self.assertEqual(json.loads(stdout), {'state': 'LOCKED', 'deletion_complete': False})
            create.assert_called_once_with(self.role_id, self.key)
            create.return_value.step.assert_called_once_with(subject=self.subject, request_id=self.request,
                                                             synthetic_target=(self.vault, self.capsule))

    def test_uncertain_write_fails_once_without_returning_sdk_details(self):
        with patch.object(worker, '_dispatcher') as create:
            create.return_value.step.side_effect = TimeoutError(self.capsule)
            result, stdout, stderr = self.execute(self.environment)
            self.assertEqual((result, stdout), (1, ''))
            self.assertNotIn(self.capsule, stderr)
            self.assertIn('Verify the exact target', stderr)
            create.return_value.step.assert_called_once()

    def test_sts_checks_exact_immutable_role_before_data_clients(self):
        session = Mock()
        session.get_credentials.return_value = SimpleNamespace(method='container-role')
        session.resource.return_value.Table.return_value.name = worker.AUTH
        sts, dynamodb, kms = Mock(), Mock(), Mock()
        # The SDK supplies configured options in addition to the service name.
        session.client.side_effect = lambda service, **_: {'sts': sts, 'dynamodb': dynamodb, 'kms': kms}[service]
        caller = {
            'Account': worker.ACCOUNT,
            'Arn': f'arn:aws:sts::{worker.ACCOUNT}:assumed-role/{worker.ROLE_NAME}/synthetic',
            'UserId': f'{self.role_id}:synthetic',
        }
        with patch.object(worker.boto3, 'Session', return_value=session):
            for changes in ({'UserId': 'different:synthetic'}, {'Account': '000000000000'},
                            {'Arn': caller['Arn'].replace(worker.ROLE_NAME, 'different-role')}):
                sts.get_caller_identity.return_value = {**caller, **changes}
                with self.assertRaises(ValueError):
                    worker._dispatcher(self.role_id, self.key)
            self.assertEqual([call.args[0] for call in session.client.call_args_list], ['sts'] * 3)
            session.resource.assert_not_called()
            session.reset_mock()
            sts.get_caller_identity.return_value = caller
            dispatcher = worker._dispatcher(self.role_id, self.key)
            session.resource.return_value.Table.assert_called_once_with(worker.AUTH)
            self.assertEqual([call.args[0] for call in session.client.call_args_list],
                             ['sts', 'dynamodb', 'kms'])
            for call in session.client.call_args_list:
                self.assertEqual(call.kwargs['config'].retries, {'total_max_attempts': 1})
                self.assertTrue(call.kwargs['config'].ignore_configured_endpoint_urls)
            self.assertEqual((dispatcher.identity.vault_table, dispatcher.identity.capsule_table,
                              dispatcher.deletion.registry_table),
                             (worker.VAULT, worker.CAPSULE, worker.REGISTRY))
