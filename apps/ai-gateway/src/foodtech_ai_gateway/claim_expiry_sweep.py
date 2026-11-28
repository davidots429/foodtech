"""Bounded recovery deletion of due encrypted Claim Check items."""

from dataclasses import dataclass
from decimal import Decimal

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from .claim_check import ClaimReference, EXPIRY_BUCKETS, expiry_bucket
from .claim_check_queue import ClaimConflict, purge_claim

INDEX_NAME = "claim-expiry"
PAGE_SIZE = 25


@dataclass(frozen=True)
class SweepReport:
    checked: int
    purge_confirmed: int
    invalid: int
    changed: int
    more_buckets: int


def sweep_expired_claims(client, *, table_name, now):
    """Cover one bounded page per bucket using metadata, with no decryption."""
    if type(now) is not int or not 1 <= now < 2**63:
        raise ValueError("invalid claim expiry cut-off")
    serializer, deserializer = TypeSerializer(), TypeDeserializer()
    checked = purged = invalid = changed = more = 0
    for bucket in EXPIRY_BUCKETS:
        page = client.query(
            TableName=table_name,
            IndexName=INDEX_NAME,
            KeyConditionExpression="expiry_bucket = :bucket AND expires_at <= :now",
            ExpressionAttributeValues={":bucket": serializer.serialize(bucket), ":now": serializer.serialize(now)},
            ProjectionExpression="pk, sk, attempt_id, tenant_pseudonym, expires_at",
            Select="SPECIFIC_ATTRIBUTES",
            Limit=PAGE_SIZE,
        )
        more += bool(page.get("LastEvaluatedKey"))
        for item in page.get("Items", []):
            checked += 1
            try:
                row = {name: deserializer.deserialize(value) for name, value in item.items()}
                pk, expires = row["pk"], row["expires_at"]
                if (not isinstance(pk, str) or not pk.startswith("CLAIM#") or row["sk"] != "META"
                        or not isinstance(expires, Decimal) or not expires.is_finite()
                        or not 1 <= expires <= now or expires != int(expires)):
                    raise ValueError
                reference = ClaimReference(pk[6:], row["attempt_id"], row["tenant_pseudonym"], int(expires))
                if expiry_bucket(reference.job_id) != bucket:
                    raise ValueError
            except (AttributeError, KeyError, TypeError, ValueError):
                invalid += 1
                continue
            try:
                purge_claim(client, table_name, reference, expires_before=now)
            except ClaimConflict:
                changed += 1
            else:
                purged += 1
    return SweepReport(checked, purged, invalid, changed, more)
