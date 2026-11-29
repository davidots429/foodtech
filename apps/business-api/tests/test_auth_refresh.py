import time
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

import httpx
from botocore.exceptions import ClientError, ReadTimeoutError
from fastapi import HTTPException

from foodtech_business_api import auth
from foodtech_business_api.auth_store import MemoryStore, Session
from foodtech_business_api.main import app
from foodtech_business_api.session_token_cipher import SessionTokenTemporarilyUnavailable


ENV = {
    'FOODTECH_COGNITO_ISSUER': 'https://cognito-idp.ap-southeast-2.amazonaws.com/test',
    'FOODTECH_COGNITO_DOMAIN': 'https://example.auth.ap-southeast-2.amazoncognito.com',
    'FOODTECH_CUSTOMER_CLIENT_ID': 'customer', 'FOODTECH_ADMIN_CLIENT_ID': 'admin',
    'FOODTECH_CUSTOMER_CALLBACK': 'http://localhost/callback', 'FOODTECH_ADMIN_CALLBACK': 'http://localhost/admin',
    'FOODTECH_CUSTOMER_WEB': 'http://localhost/customer', 'FOODTECH_ADMIN_WEB': 'http://localhost/admin',
    'FOODTECH_SECURE_COOKIES': 'false',
}


class FakeCipher:
    def open(self, ciphertext, session_id, surface):
        assert ciphertext == b'encrypted'
        return bytearray(b'old-refresh')

    def seal(self, token, session_id, surface):
        assert token == b'new-refresh'
        token[:] = b'\x00' * len(token)
        return b'rotated-ciphertext'


class RefreshTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict('os.environ', ENV, clear=True); self.env.start()
        self.store = MemoryStore()
        now = int(time.time())
        self.store.save_session('session-id', Session('customer', 'subject', None, 'csrf', now + 800, 0,
            access_token='old-access', refresh_ciphertext=b'encrypted', refresh_deadline=now + 800))
        self.store_patch = patch.object(auth, 'get_store', return_value=self.store); self.store_patch.start()
        self.cipher_patch = patch.object(auth, '_refresh_cipher', return_value=FakeCipher()); self.cipher_patch.start()
        self.access_patch = patch.object(auth, '_cognito_access', return_value=True); self.access_patch.start()
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test',
                                        cookies={auth.SESSION_COOKIE: 'session-id'})

    async def asyncTearDown(self):
        await self.client.aclose()
        self.access_patch.stop(); self.cipher_patch.stop(); self.store_patch.stop(); self.env.stop()

    async def test_refresh_rotates_without_exposing_tokens(self):
        tokens = {'IdToken': 'new-id', 'AccessToken': 'new-access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        with patch.object(auth, '_cognito_refresh', return_value=tokens), patch.object(auth, '_claims', side_effect=claims):
            denied = await asyncio.wait_for(self.client.post('/api/customer/session/refresh'), 3)
            self.assertEqual(denied.status_code, 403)
            response = await asyncio.wait_for(self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'}), 3)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('new-refresh', response.text)
        self.assertNotIn('new-access', response.text)
        self.assertEqual(self.store.sessions['session-id'].refresh_ciphertext, b'rotated-ciphertext')
        self.assertEqual(self.store.sessions['session-id'].refresh_version, 1)

    async def test_logout_during_cognito_request_cannot_restore_session(self):
        def refresh(*_):
            self.store.delete_session('session-id')
            return {'IdToken': 'id', 'AccessToken': 'access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        with patch.object(auth, '_cognito_refresh', side_effect=refresh), patch.object(auth, '_claims', side_effect=claims), \
             patch.object(auth, '_cognito_revoke') as revoke:
            response = await asyncio.wait_for(self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'}), 3)
        self.assertEqual(response.status_code, 409)
        self.assertNotIn('session-id', self.store.sessions)
        revoke.assert_called_once_with('customer', 'new-refresh')

    async def test_expired_access_may_only_use_refresh_path(self):
        self.store.sessions['session-id'].access_expires = int(time.time()) - 1
        for method, path in (('GET', '/api/customer/me'), ('GET', '/api/customer/example'),
                             ('POST', '/api/customer/mfa/totp/start')):
            expired = await self.client.request(method, path)
            self.assertEqual(expired.status_code, 401)
            self.assertEqual(expired.headers['x-foodtech-session-state'], 'refresh-required')
            self.assertEqual(expired.headers['cache-control'], 'no-store')
        context = await self.client.get('/api/customer/session/refresh-context')
        self.assertEqual(context.status_code, 200)
        self.assertEqual(context.headers['cache-control'], 'no-store')
        self.assertEqual(context.json(), {'csrf': 'csrf'})
        tokens = {'IdToken': 'id', 'AccessToken': 'access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        with patch.object(auth, '_cognito_refresh', return_value=tokens), patch.object(auth, '_claims', side_effect=claims):
            result = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(result.status_code, 200)
        self.assertEqual((await self.client.get('/api/customer/me')).status_code, 200)

    async def test_expired_access_marker_excludes_revoked_and_nonrefreshable_accounts(self):
        self.store.sessions['session-id'].access_expires = int(time.time()) - 1
        self.store.sessions['session-id'].refresh_deadline = int(time.time()) - 1
        response = await self.client.get('/api/customer/me')
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('x-foodtech-session-state', response.headers)
        self.store.sessions['session-id'].refresh_deadline = int(time.time()) + 800
        self.store.suspend_user('subject')
        response = await self.client.get('/api/customer/me')
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('x-foodtech-session-state', response.headers)

    async def test_kms_throttle_before_exchange_keeps_session_and_refresh_lease(self):
        cipher = FakeCipher()
        headers = {'X-CSRF-Token': 'csrf'}
        path = '/api/customer/session/refresh'
        with (patch.object(auth, '_refresh_cipher', return_value=cipher),
              patch.object(cipher, 'open', side_effect=SessionTokenTemporarilyUnavailable()),
              patch.object(auth, '_cognito_refresh') as exchange):
            temporary = await self.client.post(path, headers=headers)
            exchange.assert_not_called()
        self.assertEqual(temporary.status_code, 503)
        self.assertEqual(temporary.headers['retry-after'], '30')
        self.assertEqual(temporary.headers['cache-control'], 'no-store')
        self.assertEqual(self.store.sessions['session-id'].refresh_ciphertext, b'encrypted')
        self.assertEqual((await self.client.post(path, headers=headers)).status_code, 409)

    async def test_explicit_exchange_throttle_is_retryable_without_sdk_replay(self):
        error = ClientError({'Error': {'Code': 'TooManyRequestsException'}}, 'GetTokensFromRefreshToken')
        with patch.object(auth.boto3, 'client') as factory, patch.object(auth, '_cognito_revoke') as revoke:
            factory.return_value.get_tokens_from_refresh_token.side_effect = error
            response = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(factory.call_args.kwargs['config'].retries['total_max_attempts'], 1)
            factory.return_value.get_tokens_from_refresh_token.assert_called_once()
            revoke.assert_not_called()
        self.assertEqual(self.store.sessions['session-id'].refresh_version, 0)

    async def test_ambiguous_exchange_is_terminal(self):
        error = ReadTimeoutError(endpoint_url='https://cognito.example.test')
        with patch.object(auth, '_cognito_refresh', side_effect=error) as exchange:
            response = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('x-foodtech-session-state', response.headers)
        exchange.assert_called_once()

    async def test_authority_read_failure_after_exchange_is_terminal_and_revokes_orphan(self):
        tokens = {'IdToken': 'new-id', 'AccessToken': 'new-access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        authority = AsyncMock(side_effect=[True, HTTPException(503, 'Unavailable')])
        with (patch.object(auth, '_checked_cognito_access', authority),
              patch.object(auth, '_cognito_refresh', return_value=tokens), patch.object(auth, '_claims', side_effect=claims),
              patch.object(auth, '_cognito_revoke') as revoke):
            response = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('x-foodtech-session-state', response.headers)
        self.assertEqual(self.store.sessions['session-id'].refresh_version, 0)
        revoke.assert_called_once_with('customer', 'new-refresh')

    async def test_context_rejects_revoked_or_nonrefreshable_sessions(self):
        self.store.sessions['session-id'].refresh_ciphertext = None
        self.assertEqual((await self.client.get('/api/customer/session/refresh-context')).status_code, 401)
        self.store.sessions['session-id'].refresh_ciphertext = b'encrypted'
        self.store.suspend_user('subject')
        self.assertEqual((await self.client.get('/api/customer/session/refresh-context')).status_code, 401)

    async def test_logout_deletes_first_and_revokes_latest_token(self):
        def revoke(client_id, token):
            self.assertNotIn('session-id', self.store.sessions)
            self.assertEqual((client_id, token), ('customer', 'old-refresh'))
        with patch.object(auth, '_cognito_revoke', side_effect=revoke):
            response = await self.client.post('/api/customer/logout', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['cognitoTokenRevoked'])
        self.assertNotIn('old-refresh', response.text)

    async def test_logout_still_deletes_if_revocation_fails(self):
        with patch.object(auth, '_cognito_revoke', side_effect=ValueError('failure')):
            response = await self.client.post('/api/customer/logout', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['cognitoTokenRevoked'])
        self.assertNotIn('session-id', self.store.sessions)

    async def test_suspension_during_refresh_rejects_and_revokes_rotated_token(self):
        def refresh(*_):
            self.store.suspend_user('subject')
            return {'IdToken': 'id', 'AccessToken': 'access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        with patch.object(auth, '_cognito_refresh', side_effect=refresh), \
             patch.object(auth, '_claims', side_effect=claims), patch.object(auth, '_cognito_revoke') as revoke:
            response = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('session-id', self.store.sessions)
        revoke.assert_called_once_with('customer', 'new-refresh')

    async def test_deletion_lock_during_refresh_rejects_and_revokes_rotated_token(self):
        def refresh(*_):
            self.store.principals['subject'] = {'epoch': 0, 'deletion_lock_request': 'request-1'}
            return {'IdToken': 'id', 'AccessToken': 'access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400}]
        with patch.object(auth, '_cognito_refresh', side_effect=refresh), \
             patch.object(auth, '_claims', side_effect=claims), patch.object(auth, '_cognito_revoke') as revoke:
            response = await self.client.post('/api/customer/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 401)
        self.assertNotIn('session-id', self.store.sessions)
        revoke.assert_called_once_with('customer', 'new-refresh')

    async def test_admin_group_removal_rejects_and_revokes_rotated_token(self):
        self.store.sessions['session-id'].surface = 'admin'
        tokens = {'IdToken': 'id', 'AccessToken': 'access', 'RefreshToken': 'new-refresh'}
        claims = [{'sub': 'subject'}, {'sub': 'subject', 'exp': time.time() + 400, 'cognito:groups': []}]
        with patch.object(auth, '_cognito_refresh', return_value=tokens), \
             patch.object(auth, '_claims', side_effect=claims), patch.object(auth, '_cognito_revoke') as revoke:
            response = await self.client.post('/api/admin/session/refresh', headers={'X-CSRF-Token': 'csrf'})
        self.assertEqual(response.status_code, 401)
        revoke.assert_called_once_with('admin', 'new-refresh')
