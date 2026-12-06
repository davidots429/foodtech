"""Runtime-only public demo controls shared by the BFF and execution services."""

import os
from time import time
from uuid import UUID


def public_demo_mode() -> bool:
    # Invalid values fail closed as demo mode. General development behavior is
    # preserved only when the switch is absent or explicitly false.
    return os.getenv("FOODTECH_PUBLIC_DEMO", "false") != "false"


def public_demo_open() -> bool:
    if os.getenv("FOODTECH_PUBLIC_DEMO") != "true":
        return False
    try:
        deadline = int(os.environ["FOODTECH_PUBLIC_DEMO_END_EPOCH"])
    except (KeyError, ValueError):
        return False
    return time() < deadline


def external_demo_allowed(subject: str) -> bool:
    if not public_demo_mode():
        return True
    if not public_demo_open():
        return False
    try:
        presenter = os.environ["FOODTECH_PUBLIC_DEMO_PRESENTER_SUB"]
        return str(UUID(presenter)) == presenter == subject
    except (KeyError, ValueError):
        return False
