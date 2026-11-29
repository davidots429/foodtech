"""Physical registry keys reserved for dedicated customer chat."""

import re


CHAT_EXECUTION_KIND = "CHATEXEC"
CHAT_EXECUTION_PREFIX = f"{CHAT_EXECUTION_KIND}#"
CHAT_ACTIVE_POINTER = "CHAT#ACTIVE"


def chat_active_partition(tenant_id: str) -> str:
    return f"CHATACTIVE#{tenant_id}"


def is_chat_execution_partition(partition: str) -> bool:
    return re.fullmatch(r"CHATEXEC#[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", partition) is not None
