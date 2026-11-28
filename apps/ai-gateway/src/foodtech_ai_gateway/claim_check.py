"""Short-lived encrypted input references for asynchronous AI execution."""

import json
import re
from dataclasses import asdict, dataclass, field
from uuid import UUID

import aws_encryption_sdk
from aws_cryptographic_material_providers.mpl import AwsCryptographicMaterialProviders
from aws_cryptographic_material_providers.mpl.config import MaterialProvidersConfig
from aws_cryptographic_material_providers.mpl.models import CreateAwsKmsKeyringInput
from aws_encryption_sdk import CommitmentPolicy
from aws_encryption_sdk.identifiers import Algorithm

SUITE = Algorithm.AES_256_GCM_HKDF_SHA512_COMMIT_KEY_ECDSA_P384
MAX_PAYLOAD_BYTES = 32768
MAX_ENVELOPE_BYTES = 65536
MAX_RETENTION_SECONDS = 300
EXPIRY_BUCKETS = tuple(f"EXPIRY#{index}" for index in range(8))


def expiry_bucket(job_id: str) -> str:
    return EXPIRY_BUCKETS[int(job_id[-1], 16) % len(EXPIRY_BUCKETS)]


def _unique_json_object(pairs):
    values = {}
    for key, value in pairs:
        if key in values:
            raise ValueError('duplicate claim field')
        values[key] = value
    return values


@dataclass(frozen=True)
class ClaimReference:
    job_id: str
    attempt_id: str
    tenant_pseudonym: str = field(repr=False)
    expires_at: int

    def __post_init__(self):
        try:
            if any(not isinstance(value, str) or str(UUID(value)) != value for value in (self.job_id, self.attempt_id)):
                raise ValueError
            if (not isinstance(self.tenant_pseudonym, str)
                    or not re.fullmatch(r'[A-Za-z0-9_.-]{8,256}', self.tenant_pseudonym)
                    or type(self.expires_at) is not int or not 1 <= self.expires_at < 2**63):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValueError('invalid AI claim reference') from None

    @classmethod
    def start(cls, *, job_id, attempt_id, tenant_pseudonym, now, performance_target_seconds):
        if (type(now) is not int or now < 1 or type(performance_target_seconds) is not int
                or performance_target_seconds < 1):
            raise ValueError('approved claim retention target required')
        expires_at = now + min(performance_target_seconds * 10, MAX_RETENTION_SECONDS)
        return cls(job_id, attempt_id, tenant_pseudonym, expires_at)

    def queue_body(self):
        return json.dumps(asdict(self), separators=(',', ':'), sort_keys=True)

    @classmethod
    def from_queue_body(cls, body):
        if not isinstance(body, str) or not 1 <= len(body) <= 1024:
            raise ValueError('invalid AI claim message')
        try:
            fields = json.loads(body, object_pairs_hook=_unique_json_object)
            return cls(**fields)
        except (ValueError, TypeError, RecursionError):
            raise ValueError('invalid AI claim message') from None


@dataclass(frozen=True)
class EncryptedClaim:
    reference: ClaimReference
    policy_version: str
    encrypted_payload: bytes = field(repr=False)
    encrypted_dek: bytes = field(repr=False)

    def __post_init__(self):
        if (not isinstance(self.reference, ClaimReference) or not isinstance(self.policy_version, str)
                or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', self.policy_version)
                or not isinstance(self.encrypted_payload, bytes) or not 1 <= len(self.encrypted_payload) <= MAX_ENVELOPE_BYTES
                or not isinstance(self.encrypted_dek, bytes) or not 1 <= len(self.encrypted_dek) <= 8192):
            raise ValueError('invalid encrypted AI claim')


class ClaimCipher:
    def __init__(self, *, kms_client, key_arn, environment, sdk=None, providers=None):
        if (not isinstance(key_arn, str)
                or not re.fullmatch(r'arn:aws:kms:ap-southeast-2:[0-9]{12}:key/[A-Za-z0-9-]+', key_arn)
                or not isinstance(environment, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,31}', environment)):
            raise ValueError('invalid AI claim key configuration')
        self.key_arn, self.environment = key_arn, environment
        self.kms = kms_client
        self.sdk = sdk or aws_encryption_sdk.EncryptionSDKClient(
            commitment_policy=CommitmentPolicy.REQUIRE_ENCRYPT_REQUIRE_DECRYPT, max_encrypted_data_keys=1)
        self.providers = providers or AwsCryptographicMaterialProviders(config=MaterialProvidersConfig())

    def _context(self, reference, policy_version):
        if not isinstance(policy_version, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}', policy_version):
            raise ValueError('invalid AI claim policy')
        return {
            'purpose': 'AI_CLAIM_CHECK', 'schema_version': '1', 'environment': self.environment,
            **{name: str(value) for name, value in asdict(reference).items()}, 'policy_version': policy_version,
        }

    def _keyring(self):
        return self.providers.create_aws_kms_keyring(input=CreateAwsKmsKeyringInput(
            kms_key_id=self.key_arn, kms_client=self.kms))

    @staticmethod
    def _encrypted_key(header, context):
        actual = header.encryption_context
        if (header.algorithm != SUITE or not set(actual) <= set(context) | {'aws-crypto-public-key'}
                or any(actual.get(key) != value for key, value in context.items())
                or len(header.encrypted_data_keys) != 1):
            raise ValueError('invalid AI claim encryption metadata')
        wrapped, = header.encrypted_data_keys
        return wrapped.encrypted_data_key

    def seal(self, reference, *, policy_version, payload):
        if not isinstance(payload, bytearray):
            raise TypeError('mutable AI claim payload required')
        try:
            if not 1 <= len(payload) <= MAX_PAYLOAD_BYTES:
                raise ValueError('invalid AI claim payload length')
            context = self._context(reference, policy_version)
            frame, header = self.sdk.encrypt(source=bytes(payload), keyring=self._keyring(),
                                             encryption_context=context, algorithm=SUITE)
            return EncryptedClaim(reference, policy_version, frame, self._encrypted_key(header, context))
        except Exception:
            raise ValueError('unable to encrypt AI claim') from None
        finally:
            payload[:] = b'\x00' * len(payload)

    def open(self, claim):
        try:
            context = self._context(claim.reference, claim.policy_version)
            plaintext, header = self.sdk.decrypt(source=claim.encrypted_payload, keyring=self._keyring(),
                                                 encryption_context=context)
            if (self._encrypted_key(header, context) != claim.encrypted_dek
                    or not 1 <= len(plaintext) <= MAX_PAYLOAD_BYTES):
                raise ValueError
            return bytearray(plaintext)
        except Exception:
            raise ValueError('unable to decrypt AI claim') from None
