"""Explicit runtime settings and scoped AWS clients for AI Claim Check."""

import re
import time
from base64 import urlsafe_b64encode
from dataclasses import dataclass

import boto3

from .claim_check import ClaimCipher
from .claim_check_queue import ClaimCheckQueue, DynamoClaimStore
from .external_claim_intake import ExternalClaimIntake

REGION = "ap-southeast-2"
PREFIX = "FOODTECH_AI_CLAIM_"
KEY_ARN = r"arn:aws:kms:ap-southeast-2:(\d{12}):key/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


@dataclass(frozen=True)
class ClaimRuntimeSettings:
    table: str
    queue_url: str
    envelope_key: str
    account: str

    @classmethod
    def load(cls, environment):
        table = environment.get(PREFIX + "TABLE", "")
        queue_url = environment.get(PREFIX + "QUEUE_URL", "")
        envelope_key = environment.get(PREFIX + "ENVELOPE_KEY_ARN", "")
        key = re.fullmatch(KEY_ARN, envelope_key)
        if (environment.get("FOODTECH_STAGE", "dev") != "dev" or table != "foodtech-ai-claims-dev"
                or not key or queue_url != f"https://sqs.{REGION}.amazonaws.com/{key[1]}/foodtech-ai-claims-dev"):
            raise ValueError("invalid development AI claim runtime settings")
        return cls(table, queue_url, envelope_key, key[1])

    def queue(self, registry, *, sqs, kms):
        if (registry.client.meta.region_name != REGION
                or registry.resource.meta.client.meta.region_name != REGION):
            raise ValueError("AI claim registry is outside the development region")
        return ClaimCheckQueue(
            store=DynamoClaimStore(client=registry.client, table_name=self.table, registry=registry),
            kms_cipher=ClaimCipher(kms_client=kms, key_arn=self.envelope_key, environment="dev"),
            sqs=sqs, queue_url=self.queue_url, clock=time.time,
        )


@dataclass(frozen=True)
class ClaimPseudonym:
    kms: object
    key_arn: str
    version: str

    def __call__(self, tenant_id, period):
        if (not isinstance(tenant_id, str) or not 1 <= len(tenant_id) <= 128
                or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)):
            raise ValueError("invalid AI claim pseudonym scope")
        values = ("v1", "ai_claim", period, self.version, tenant_id)
        encoded = [value.encode("utf-8") for value in values]
        message = b"".join(len(value).to_bytes(4, "big") + value for value in encoded)
        response = self.kms.generate_mac(KeyId=self.key_arn, Message=message, MacAlgorithm="HMAC_SHA_256")
        mac = response.get("Mac")
        if (response.get("KeyId") != self.key_arn or response.get("MacAlgorithm") != "HMAC_SHA_256"
                or not isinstance(mac, bytes) or len(mac) != 32):
            raise ValueError("invalid AI claim pseudonym result")
        encoded_mac = urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")
        return f"psn.v1.ai_claim.{period}.{self.version}.{encoded_mac}"


def intake_factory(environment):
    mode = environment.get(PREFIX + "ENABLED", "false")
    if mode == "false":
        return None
    if mode != "true" or environment.get("FOODTECH_EXTERNAL_EXECUTION_ENABLED") != "true":
        raise ValueError("invalid AI claim intake mode")

    settings = ClaimRuntimeSettings.load(environment)
    mac_key = environment.get(PREFIX + "PSEUDONYM_KEY_ARN", "")
    mac_version = environment.get(PREFIX + "PSEUDONYM_KEY_VERSION", "")
    policy_version = environment.get(PREFIX + "POLICY_VERSION", "")
    target = environment.get(PREFIX + "PERFORMANCE_TARGET_SECONDS", "")
    key = re.fullmatch(KEY_ARN, mac_key)
    if (not key or key[1] != settings.account
            or mac_key == settings.envelope_key or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", mac_version)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", policy_version)
            or not re.fullmatch(r"[1-9][0-9]{0,5}", target)):
        raise ValueError("invalid AI claim intake settings")
    session = boto3.session.Session(region_name=REGION)
    kms, sqs = session.client("kms"), session.client("sqs")
    pseudonym = ClaimPseudonym(kms, mac_key, mac_version)

    def build(registry):
        return ExternalClaimIntake(queue=settings.queue(registry, sqs=sqs, kms=kms), pseudonym=pseudonym,
                                   performance_target_seconds=int(target), policy_version=policy_version)

    return build
