"""Run one opt-in development pass from ordinary withdrawal expiry to locking."""

import json
import os
import re
import signal
import sys

from .withdrawal_expiry_worker import ACCOUNT, REGION, _dispatcher


PREFIX = "FOODTECH_WITHDRAWAL_DUE_"
ROLE_NAME = "foodtech-withdrawal-due-task-dev"
ROLE_ARN = f"arn:aws:iam::{ACCOUNT}:role/{ROLE_NAME}"
PASS_SECONDS = 60
PAGE_SIZE = 20
MAX_PAGES_PER_STATE = 3
OUTCOMES = {"LOCKED", "STALE", "NOT_DUE", "RECOVERY_REQUIRED", "BLOCKED", "RECONCILIATION_REQUIRED"}
UNRESOLVED = {"RECOVERY_REQUIRED", "BLOCKED", "RECONCILIATION_REQUIRED"}


class _PassDeadlineExceeded(BaseException):
    """Escape nested SDK or candidate exception handlers and end the pass."""


def _configuration():
    if (os.getenv(PREFIX + "ENABLED") != "true" or os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv("AWS_EXECUTION_ENV") != "AWS_ECS_FARGATE"
            or os.getenv("AWS_REGION") != REGION or os.getenv(PREFIX + "ROLE_ARN") != ROLE_ARN):
        raise ValueError("explicit withdrawal due task configuration is required")
    role_id, key = os.environ[PREFIX + "ROLE_ID"], os.environ[PREFIX + "LOCATOR_KEY_ARN"]
    key_pattern = rf"arn:aws:kms:{REGION}:{ACCOUNT}:key/[a-f0-9]{{8}}(?:-[a-f0-9]{{4}}){{3}}-[a-f0-9]{{12}}"
    if not re.fullmatch(r"AROA[A-Z0-9]{17}", role_id) or not re.fullmatch(key_pattern, key):
        raise ValueError("unreviewed withdrawal due task input")
    return role_id, key


def _expire(*_):
    raise _PassDeadlineExceeded


def _report(result):
    counts, pages, truncated = result["counts"], result["pages"], result["truncated"]
    if (type(counts) is not dict or not counts.keys() <= OUTCOMES
            or any(type(value) is not int or value <= 0 for value in counts.values())
            or type(pages) is not int or not 2 <= pages <= 2 * MAX_PAGES_PER_STATE
            or sum(counts.values()) > pages * PAGE_SIZE or type(truncated) is not bool):
        raise ValueError("unexpected withdrawal due pass result")
    return {"counts": counts, "pages": pages, "truncated": truncated, "deletion_complete": False}


def main() -> int:
    try:
        role_id, key = _configuration()
    except (KeyError, ValueError):
        print("Explicit withdrawal due task configuration is required.", file=sys.stderr)
        return 2
    previous = signal.signal(signal.SIGALRM, _expire)
    signal.alarm(PASS_SECONDS)
    try:
        dispatcher = _dispatcher(role_id, key, role_name=ROLE_NAME)
        result = dispatcher.dispatch_due_pass(page_size=PAGE_SIZE, max_pages_per_state=MAX_PAGES_PER_STATE)
        report = _report(result)
    except (_PassDeadlineExceeded, Exception):
        print("Withdrawal due pass was not confirmed. Review durable state before retrying.", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
    print(json.dumps(report, sort_keys=True))
    return int(report["truncated"] or bool(report["counts"].keys() & UNRESOLVED))


if __name__ == "__main__":
    raise SystemExit(main())
