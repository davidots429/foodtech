"""Run one exact-target recovery of a withdrawn customer's expired local chat."""

import json
import os
import re
import signal
import sys
from datetime import datetime, timezone
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError

from .registry import RegistryConflict
from .reservation_recovery_runtime import registry_factory


PREFIX = "FOODTECH_WITHDRAWAL_CHAT_RECOVERY_"
ROLE_NAME = "foodtech-withdrawal-chat-recovery-task-dev"
DELETION_TABLE = "foodtech-deletion-registry-dev"


class RecoveryDeadline(Exception):
    pass


def _expire(*_):
    raise RecoveryDeadline("withdrawal chat recovery exceeded its time limit")


def main() -> int:
    try:
        if os.getenv(PREFIX + "ENABLED") != "true":
            raise ValueError("explicit withdrawal chat recovery is required")
        role_arn = os.environ[PREFIX + "ROLE_ARN"]
        subject = os.environ[PREFIX + "SUBJECT"]
        execution_id = os.environ[PREFIX + "EXECUTION_ID"]
        request_id = os.environ[PREFIX + "REQUEST_ID"]
        epoch = os.environ[PREFIX + "LOCKED_EPOCH"]
        seconds = os.getenv(PREFIX + "MAX_SECONDS", "60")
        if (not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", subject)
                or str(UUID(execution_id)) != execution_id or str(UUID(request_id)) != request_id
                or not re.fullmatch(r"0|[1-9][0-9]{0,18}", epoch) or int(epoch) >= 2**63
                or not re.fullmatch(r"[1-9][0-9]{1,2}", seconds) or not 10 <= int(seconds) <= 120):
            raise ValueError("invalid withdrawal chat target or time limit")
    except (KeyError, ValueError):
        print("Explicit valid withdrawal chat scope and bounds are required.", file=sys.stderr)
        return 2

    previous = signal.signal(signal.SIGALRM, _expire)
    signal.alarm(int(seconds))
    try:
        factory = registry_factory(role_name=ROLE_NAME, role_arn=role_arn)
        registry = factory(datetime.now(timezone.utc).strftime("%Y-%m"))
        recovered = registry.reconcile_withdrawn_customer_chat(execution_id, subject=subject, request_id=request_id,
            deletion_registry_table=DELETION_TABLE, expected_locked_epoch=int(epoch))
    except (RecoveryDeadline, RegistryConflict, BotoCoreError, ClientError, ValueError):
        # A timeout or transport failure can occur after the transaction commits.
        print("Withdrawal chat recovery was not confirmed. Verify the exact target before retrying.", file=sys.stderr)
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)

    print(json.dumps({"recovered": recovered is True, "deletion_complete": False}))
    return 0 if recovered is True else 1


if __name__ == "__main__":
    sys.exit(main())
