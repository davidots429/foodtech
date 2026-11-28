"""Consume a bound AI claim through the existing external execution policy."""

import asyncio
import json

from .claim_check_queue import ClaimConflict
from .external_flow import FIXTURE_PROMPT
from .policy import Caller


class ExternalClaimWorker:
    def __init__(self, *, queue, service):
        if queue.store.registry is not service.registry:
            raise ValueError('AI claim worker registry does not match storage')
        self.queue, self.service = queue, service

    def _binding(self, reference):
        execution = self.queue.store.execution_binding(reference)
        if execution is None:
            raise ClaimConflict('AI claim execution binding unavailable')
        return execution

    def process(self, message):
        return self.queue.process(message, execute=self._execute, record_expired=self._record_expired,
                                  already_started=lambda ref: self._binding(ref).state != 'PENDING')

    def _record_expired(self, reference):
        self.queue.store.record_expired(reference, now=int(self.queue.clock()))

    def _execute(self, reference, payload):
        binding = self._binding(reference)
        if binding.state != 'PENDING':
            return 'SETTLED'
        try:
            inputs = json.loads(payload)
            if inputs != {'tenant_id': binding.tenant_id, 'prompt': FIXTURE_PROMPT}:
                raise ValueError
        except (TypeError, ValueError, UnicodeError, RecursionError):
            raise ClaimConflict('invalid synthetic AI claim input') from None
        outcome = asyncio.run(self.service.execute_external(
            Caller('business-api', binding.tenant_id), reference.job_id, FIXTURE_PROMPT,
            expected_epoch=binding.epoch, expires_at=reference.expires_at))
        if outcome.state in {'SUCCEEDED', 'FAILED', 'INDETERMINATE'}:
            return 'SETTLED'
        if outcome.state == 'DENIED':
            if outcome.error_code == 'EXPIRED_RETRY_REQUIRED':
                self._record_expired(reference)
                return 'SETTLED'
            if self._binding(reference).state != 'PENDING':
                return 'SETTLED'
        return 'RETRY'
