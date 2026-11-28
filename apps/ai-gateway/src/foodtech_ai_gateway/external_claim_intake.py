"""Authenticated handoff from a reviewed synthetic quote to a durable AI claim."""

import json
from datetime import datetime, timezone
from uuid import uuid4

from .claim_check import ClaimReference
from .claim_check_queue import ClaimConflict
from .external_flow import ExternalFlow, ExternalFlowError, FIXTURE_ID, FIXTURE_PROMPT


class ExternalClaimIntake:
    def __init__(self, *, queue, pseudonym, performance_target_seconds, policy_version):
        self.queue, self.pseudonym = queue, pseudonym
        self.performance_target_seconds, self.policy_version = performance_target_seconds, policy_version

    def reconcile_expiry(self, *, tenant_id, execution_id):
        now = int(self.queue.clock())
        reference = self.queue.store.expired_pending_reference(execution_id, tenant_id=tenant_id, now=now)
        if reference is not None:
            self.queue.store.purge(reference)
            self.queue.store.record_expired(reference, now=now)

    def confirm(self, *, registry, tenant_id, auth_epoch, quote_id, notice_version):
        if registry is not self.queue.store.registry or type(auth_epoch) is not int or not 0 <= auth_epoch < 2**63:
            raise ClaimConflict('valid queued AI caller required')
        registry.begin_request()
        quote = registry.quote(quote_id)
        if (not quote or quote['tenant_id'] != tenant_id or quote['notice_version'] != notice_version
                or quote['fixture_id'] != FIXTURE_ID):
            raise ExternalFlowError('QUOTE_UNAVAILABLE')

        def prepare(execution_id):
            now = int(self.queue.clock())
            period = datetime.fromtimestamp(now, timezone.utc).strftime('%Y-%m')
            reference = ClaimReference.start(job_id=execution_id, attempt_id=str(uuid4()),
                tenant_pseudonym=self.pseudonym(tenant_id, period), now=now,
                performance_target_seconds=self.performance_target_seconds)
            raw = bytearray(json.dumps({'tenant_id': tenant_id, 'prompt': FIXTURE_PROMPT},
                                       separators=(',', ':')).encode('utf-8'))
            claim = self.queue.cipher.seal(reference, policy_version=self.policy_version, payload=raw)
            return reference, self.queue.store.initial_write(claim)

        execution_id = quote['execution_id']
        if quote['state'] == 'OPEN':
            try:
                execution_id = ExternalFlow(registry).confirm(tenant_id, quote_id, notice_version,
                                                              expected_epoch=auth_epoch, prepare_claim=prepare)
            except ExternalFlowError as error:
                if error.code != 'QUOTE_CONFLICT':
                    raise
        elif quote['state'] != 'USED':
            raise ExternalFlowError('QUOTE_UNAVAILABLE')

        reference = self.queue.store.confirmed_reference(execution_id, tenant_id=tenant_id, auth_epoch=auth_epoch)
        binding = None if reference is None else self.queue.store.execution_binding(reference)
        if binding is None or (binding.tenant_id, binding.epoch) != (tenant_id, auth_epoch):
            raise ExternalFlowError('QUOTE_UNAVAILABLE')
        if binding.state == 'PENDING':
            if self.queue.clock() >= reference.expires_at:
                self.queue.store.purge(reference)
                self.queue.store.record_expired(reference, now=int(self.queue.clock()))
                binding = self.queue.store.execution_binding(reference)
                if binding is None:
                    raise ClaimConflict('queued AI execution changed')
            else:
                self.queue.store.verify_publish(reference, tenant_id=tenant_id, auth_epoch=auth_epoch)
                self.queue.publish_existing(reference)
        return {'execution_id': execution_id, 'state': binding.state}
