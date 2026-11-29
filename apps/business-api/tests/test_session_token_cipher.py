import unittest
from types import SimpleNamespace
from unittest.mock import patch

from botocore.exceptions import ReadTimeoutError
from botocore.session import get_session
from botocore.stub import Stubber

from foodtech_business_api.session_token_cipher import SessionTokenCipher, SessionTokenTemporarilyUnavailable, SUITE


class FakeProviders:
    def create_aws_kms_keyring(self, *, input):
        return object()


class FakeSDK:
    def encrypt(self, *, source, keyring, encryption_context, algorithm):
        self.source = source
        self.context = encryption_context
        return b'encrypted', SimpleNamespace(algorithm=algorithm)

    def decrypt(self, *, source, keyring, encryption_context):
        if encryption_context != self.context:
            raise ValueError('context mismatch')
        return self.source, SimpleNamespace(algorithm=SUITE, encryption_context=self.context)


class SessionTokenCipherTest(unittest.TestCase):
    def setUp(self):
        self.sdk = FakeSDK()
        self.cipher = SessionTokenCipher('arn:aws:kms:region:account:key/id', 'dev',
                                         kms_client=object(), sdk=self.sdk, providers=FakeProviders())
        self.session = 'session-1234567890'

    def test_round_trip_binds_session_and_surface_and_wipes_input(self):
        token = bytearray(b'sensitive-refresh-token')
        encrypted = self.cipher.seal(token, self.session, 'customer')
        self.assertEqual(token, bytes(len(token)))
        self.assertNotIn(self.session, str(self.sdk.context))
        self.assertEqual(self.cipher.open(encrypted, self.session, 'customer'), b'sensitive-refresh-token')
        for session, surface in [('other-session-12345', 'customer'), (self.session, 'admin')]:
            with self.assertRaises(ValueError):
                self.cipher.open(encrypted, session, surface)

    def test_invalid_input_wipes_buffer(self):
        token = bytearray(b'sensitive')
        with self.assertRaises(ValueError):
            self.cipher.seal(token, self.session, 'invalid')
        self.assertEqual(token, bytes(len(token)))
        with self.assertRaises(ValueError):
            self.cipher.open(b'', self.session, 'customer')

    def test_decrypted_header_must_match_context_and_suite(self):
        token = bytearray(b'secret')
        encrypted = self.cipher.seal(token, self.session, 'customer')
        self.sdk.decrypt = lambda **kwargs: (b'secret', SimpleNamespace(algorithm=object(), encryption_context=self.sdk.context))
        with self.assertRaises(ValueError):
            self.cipher.open(encrypted, self.session, 'customer')

    def test_real_keyring_distinguishes_only_retryable_kms_failures(self):
        client = get_session().create_client("kms", region_name="ap-southeast-2", aws_access_key_id="synthetic",
                                             aws_secret_access_key="synthetic")
        arn = "arn:aws:kms:ap-southeast-2:123456789012:key/12345678-1234-1234-1234-123456789012"
        cipher = SessionTokenCipher(arn, "dev", kms_client=client)
        plaintext_key = b"k" * 32
        with Stubber(client) as stub:
            stub.add_response("generate_data_key", {"Plaintext": plaintext_key, "CiphertextBlob": b"wrapped", "KeyId": arn})
            encrypted = cipher.seal(bytearray(b"synthetic-token"), self.session, "customer")
            for code in ("ThrottlingException", "KMSInternalException", "DependencyTimeoutException", "KeyUnavailableException"):
                stub.add_client_error("decrypt", service_error_code=code)
                with self.assertRaises(SessionTokenTemporarilyUnavailable):
                    cipher.open(encrypted, self.session, "customer")
            for code in ("AccessDeniedException", "InvalidCiphertextException"):
                stub.add_client_error("decrypt", service_error_code=code)
                with self.assertRaises(ValueError) as denied:
                    cipher.open(encrypted, self.session, "customer")
                self.assertNotIsInstance(denied.exception, SessionTokenTemporarilyUnavailable)
            stub.add_response("decrypt", {"Plaintext": plaintext_key, "KeyId": arn})
            self.assertEqual(cipher.open(encrypted, self.session, "customer"), b"synthetic-token")
            stub.assert_no_pending_responses()
        with patch.object(client, "decrypt", side_effect=ReadTimeoutError(endpoint_url="https://kms.example.test")):
            with self.assertRaises(SessionTokenTemporarilyUnavailable):
                cipher.open(encrypted, self.session, "customer")
