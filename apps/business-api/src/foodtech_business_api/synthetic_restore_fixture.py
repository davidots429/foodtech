"""Public, deterministic stand-ins for exercising PITR without live privacy data."""
from hashlib import sha256
import re
from uuid import UUID

REGION = "ap-southeast-2"
PURPOSES = ("billing_ledger", "identity_vault", "link_capsule")
PREFIX = "trial/restore-v1/"
BUCKET_PREFIX = "foodtech-rf-"
AFTER_S3_CONTENT = b"synthetic-after-cutoff"


def fixture_tables(account, run):
    root = f"arn:aws:dynamodb:{REGION}:{account}:table/foodtech-synrestore-{run}-"
    return {purpose: {"source_arn": root + purpose.replace("_", "-") + "-src",
                      "restored_arn": root + purpose.replace("_", "-") + "-dst"}
            for purpose in PURPOSES}


def fixture_buckets(run):
    return (f"{BUCKET_PREFIX}{run}-src-dev", f"{BUCKET_PREFIX}{run}-dst-dev")


def fixture_replay_id(source, restored, prefix):
    """Identify one exact run or reject mixing fixture and ordinary storage."""
    if not (source.startswith(BUCKET_PREFIX) or restored.startswith(BUCKET_PREFIX)):
        return None
    match = re.fullmatch(r"foodtech-rf-([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})-src-dev", source)
    if match is None or (source, restored) != fixture_buckets(match[1]) or prefix != PREFIX:
        raise ValueError("S3 fixture replay must use the exact same-run buckets and prefix")
    return match[1]


def is_fixture_replay(source, restored, prefix):
    return fixture_replay_id(source, restored, prefix) is not None


def recovery_journal_arn(account, source, restored, prefix):
    run = fixture_replay_id(source, restored, prefix)
    name = f"foodtech-synrestore-{run}-journal" if run else "foodtech-deletion-progress-dev"
    return f"arn:aws:dynamodb:{REGION}:{account}:table/{name}"


def fixture_item(run, purpose, phase):
    if purpose not in PURPOSES or phase not in ("BEFORE", "AFTER"):
        raise ValueError("unknown synthetic restore marker")
    return {"pk": {"S": f"FIXTURE#{run}"}, "sk": {"S": phase},
            "provenance": {"S": "SYNTHETIC"}, "marker": {"S": f"{purpose}:{phase.lower()}"}}


def fixture_put_request(account, run, purpose, phase):
    """Build a reviewed one-time seed request; this function never sends it."""
    if not isinstance(account, str) or not re.fullmatch("[0-9]{12}", account) or str(UUID(run)) != run:
        raise ValueError("explicit synthetic account and run required")
    item = fixture_item(run, purpose, phase)
    return {"TableName": fixture_tables(account, run)[purpose]["source_arn"], "Item": item,
            "ConditionExpression": "attribute_not_exists(pk)", "ReturnValuesOnConditionCheckFailure": "NONE"}


def fixture_s3_seed_requests(account, run, key_arn, phase):
    """Build the only approved synthetic source writes, without sending requests."""
    if (not isinstance(account, str) or not re.fullmatch(r"[0-9]{12}", account)
            or not isinstance(run, str) or str(UUID(run)) != run
            or not isinstance(key_arn, str) or not re.fullmatch(
                rf"arn:aws:kms:{REGION}:{account}:key/(?:[a-f0-9-]{{36}}|mrk-[a-f0-9]{{32}})", key_arn)):
        raise ValueError("exact synthetic seed account, run and source storage key required")
    source, _ = fixture_buckets(run)
    bound = {"Bucket": source, "ExpectedBucketOwner": account}
    writes = {
        "BEFORE": (("replaced.txt", b"synthetic-replaced-v1"), ("replaced.txt", b"synthetic-replaced-v2"),
                   ("deleted.txt", b"synthetic-deleted-v1"), ("deleted.txt", None)),
        "AFTER": (("replaced.txt", AFTER_S3_CONTENT),),
    }
    if phase not in writes:
        raise ValueError("unknown synthetic restore marker")
    requests = []
    for name, body in writes[phase]:
        fields = {**bound, "Key": PREFIX + name}
        requests.append(("delete_object", fields) if body is None else ("put_object", {
            **fields, "Body": body, "ServerSideEncryption": "aws:kms", "SSEKMSKeyId": key_arn,
        }))
    return tuple(requests)


def verify_fixture_tables(client, account, run):
    """Prove complete exact source and restored contents, not approximate ItemCount."""
    for purpose, table in fixture_tables(account, run).items():
        for field, phases in (("source_arn", ("BEFORE", "AFTER")), ("restored_arn", ("BEFORE",))):
            expected = [fixture_item(run, purpose, phase) for phase in phases]
            result = client.scan(TableName=table[field], ConsistentRead=True, Limit=len(expected) + 1)
            items = result.get("Items")
            if (not isinstance(items, list) or len(items) != len(expected) or result.get("LastEvaluatedKey")
                    or type(result.get("Count")) is not int or type(result.get("ScannedCount")) is not int
                    or result["Count"] != len(expected) or result["ScannedCount"] != len(expected)
                    or any(items.count(item) != 1 for item in expected)):
                raise ValueError("synthetic restore table inventory differs from the fixture")


def fixture_s3_digests(plan):
    expected = ((PREFIX + "deleted.txt", b"synthetic-deleted-v1"),
                (PREFIX + "deleted.txt", None),
                (PREFIX + "replaced.txt", b"synthetic-replaced-v1"),
                (PREFIX + "replaced.txt", b"synthetic-replaced-v2"))
    if len(plan.steps) != len(expected):
        raise ValueError("synthetic S3 version inventory differs from fixture")
    digests = {}
    for step, (key, body) in zip(plan.steps, expected, strict=True):
        if step.key != key or step.delete_marker != (body is None):
            raise ValueError("synthetic S3 version inventory differs from fixture")
        if body is not None:
            digests[step.key, step.source_version_id] = sha256(body).digest()
    return digests
