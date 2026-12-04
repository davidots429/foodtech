"""Coordinate guarded profile, job and meal cleanup without completing deletion.

Only a separately authenticated and authorized maintenance worker may call
this internal adapter. Writer quiescence, other stores, encrypted snapshots
and backups require independent handling before account deletion can complete.
"""
import json


class CookingDeletionRecovery:
    def _writer_quiescence_proven(self, *, subject, request_id):
        return self.writer_fence is not None and self.writer_fence.held(subject=subject, request_id=request_id)

    def __init__(self, *, profile, job, meal, aggregate, progress_store, cipher, writer_fence=None):
        for recovery in (profile, job, meal, aggregate):
            coordinator = recovery.coordinator
            if coordinator.store is not progress_store or coordinator.cipher is not cipher or \
                    recovery.recovery.store.auth_table != progress_store.auth_table or \
                    recovery.recovery.store.registry_table != progress_store.registry_table:
                raise ValueError('cooking deletion recovery dependencies do not match')
        self.profile, self.job, self.meal, self.aggregate = profile, job, meal, aggregate
        self.store, self.cipher = progress_store, cipher

        if writer_fence is not None and writer_fence.store is not progress_store:
            raise ValueError('deletion writer fence storage mismatch')
        self.writer_fence = writer_fence

    def step(self, *, authenticated_subject, request_id, limit=20):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid cooking deletion limit')
        scope = {'subject': authenticated_subject, 'request_id': request_id, 'domain': 'COOKING_RECOVERY'}
        item = self.store.load_checkpoint(cipher=self.cipher, **scope)
        if item is None:
            phase, version, schema = 'PROFILE', 0, 3
        else:
            try:
                state = json.loads(item['checkpoint'])
                if not isinstance(state, dict) or set(state) != {'schema', 'phase'} or \
                        type(state['schema']) is not int or state['schema'] not in {1, 2, 3} or \
                        state['phase'] not in {'PROFILE', 'JOB', 'MEAL', 'AGGREGATES', 'VERIFYING'} or \
                        (state['schema'] == 1 and state['phase'] == 'AGGREGATES') or \
                        type(item['version']) is not int or item['version'] < 1 or \
                        item['state'] != ('VERIFYING' if state['phase'] == 'VERIFYING' else 'IN_PROGRESS'):
                    raise ValueError
                phase, version, schema = state['phase'], item['version'], state['schema']
                if schema == 1 and phase == 'VERIFYING':
                    phase = 'AGGREGATES'
            except (KeyError, TypeError, ValueError, UnicodeError):
                raise ValueError('invalid cooking deletion checkpoint') from None
        if not self._writer_quiescence_proven(subject=authenticated_subject, request_id=request_id):
            return {'phase': 'QUIESCENCE', 'writer_quiescence_required': True}
        if schema < 3 and phase in {'AGGREGATES', 'VERIFYING'}:
            # Old outer checkpoints can skip MEAL altogether. Use the same
            # locked nested recovery to obtain its upgraded residual proof.
            meal = self.meal.step(authenticated_subject=authenticated_subject, request_id=request_id, limit=limit)
            invalid = not isinstance(meal, dict) or not isinstance(meal.get('phase'), str)
            if invalid:
                raise ValueError('invalid meal cleanup result')
            gates = {key: True for key in ('residual_found', 'source_ownership_required', 'writer_quiescence_required')
                     if meal.get(key)}
            if gates or meal['phase'] != 'VERIFYING':
                return {'phase': 'MEAL', 'domain_phase': meal['phase'], **gates}
            if phase == 'VERIFYING':
                self._save_phase(scope, version, phase)
        if phase == 'VERIFYING':
            return {'phase': 'VERIFYING'}
        recovery = {'PROFILE': self.profile, 'JOB': self.job, 'MEAL': self.meal, 'AGGREGATES': self.aggregate}[phase]
        result = recovery.step(authenticated_subject=authenticated_subject, request_id=request_id, limit=limit)
        if not isinstance(result, dict) or not isinstance(result.get('phase'), str):
            raise ValueError('invalid cooking cleanup result')
        if result.get('residual_found') or result.get('source_ownership_required') or result.get('writer_quiescence_required'):
            return {'phase': phase, 'domain_phase': result['phase'],
                    **({'residual_found': True} if result.get('residual_found') else {}),
                    **({'source_ownership_required': True} if result.get('source_ownership_required') else {}),
                    **({'writer_quiescence_required': True} if result.get('writer_quiescence_required') else {})}
        if result['phase'] != 'VERIFYING':
            return {'phase': phase, 'domain_phase': result['phase']}
        next_phase = {'PROFILE': 'JOB', 'JOB': 'MEAL', 'MEAL': 'AGGREGATES', 'AGGREGATES': 'VERIFYING'}[phase]
        self._save_phase(scope, version, next_phase)
        return {'phase': next_phase}

    def _save_phase(self, scope, version, phase):
        raw = json.dumps({'schema': 3, 'phase': phase}, sort_keys=True, separators=(',', ':')).encode('ascii')
        self.store.save_checkpoint(cipher=self.cipher, **scope, expected_version=version,
            state='VERIFYING' if phase == 'VERIFYING' else 'IN_PROGRESS', checkpoint=raw)
