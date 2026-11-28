"""Bind AI cleanup to guarded deletion-request recovery, not caller authentication."""


class AiDeletionRecovery:
    def __init__(self, *, recovery, coordinator):
        if recovery.store.auth_table != coordinator.progress.auth_table or \
                recovery.store.registry_table != coordinator.progress.registry_table:
            raise ValueError('AI recovery storage mismatch')
        self.recovery,self.coordinator=recovery,coordinator

    def step(self, *, authenticated_subject, request_id, limit=20):
        return self._under_lock(self.coordinator.step, authenticated_subject, request_id, limit=limit)

    def remove_fenced_partition_page(self, *, authenticated_subject, request_id, index, limit=20):
        return self._under_lock(self.coordinator.remove_fenced_partition_page, authenticated_subject,
                                request_id, index=index, limit=limit)

    def remove_fenced_credential_pair(self, *, authenticated_subject, request_id, index):
        return self._under_lock(self.coordinator.remove_fenced_credential_pair, authenticated_subject,
                                request_id, index=index)

    def observe_fenced_residual(self, *, authenticated_subject, request_id, start=0, limit=20):
        return self._under_lock(self.coordinator.observe_fenced_residual, authenticated_subject,
                                request_id, start=start, limit=limit)

    def _under_lock(self, operation, subject, request_id, **options):
        results = []

        def action(_internal_id, _locator):
            results.append(operation(subject=subject, request_id=request_id, **options))

        status = self.recovery.use_locked(authenticated_subject=subject, request_id=request_id, action=action)
        if status != {'status': 'DELETING'} or len(results) != 1:
            raise ValueError('AI recovery unavailable')
        return results[0]
