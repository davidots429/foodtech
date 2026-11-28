"""Bounded, resumable delivery of customer-visible external AI status."""

import asyncio
import hashlib
import json
import re
from typing import Literal

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field

POLL_SECONDS = 5
HEARTBEAT_SECONDS = 15
STREAM_SECONDS = 90
CHECK_TIMEOUT_SECONDS = 5
TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED"})


class ExternalStatus(BaseModel):
    model_config = ConfigDict(strict=True)
    execution_id: str
    state: Literal["PENDING", "RESERVED", "INDETERMINATE", "SUCCEEDED", "FAILED"]
    response_text: str | None = Field(default=None, max_length=16384)
    error_code: str | None = Field(default=None, max_length=128)
    actual_cost_usd: str | None = Field(default=None, max_length=64)
    settlement_status: str | None = Field(default=None, max_length=64)


async def status_event_stream(*, initial, cursor, authorize, load, disconnected):
    """Resume with the latest authorized snapshot, without retaining event history."""
    cursor = cursor if re.fullmatch(r"[0-9a-f]{64}", cursor) else ""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + STREAM_SECONDS
    heartbeat = loop.time() + HEARTBEAT_SECONDS
    status = initial
    yield "retry: 4000\n\n"
    try:
        while not await disconnected():
            payload = json.dumps(status.model_dump(), ensure_ascii=False, separators=(",", ":"), sort_keys=True)
            event_id = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if event_id != cursor:
                async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                    await authorize()
                yield f"id: {event_id}\nevent: status\ndata: {payload}\n\n"
                cursor = event_id
            if status.state in TERMINAL_STATES:
                yield "event: complete\ndata: {}\n\n"
                return

            now = loop.time()
            if now >= deadline:
                return
            if now >= heartbeat:
                yield ": heartbeat\n\n"
                heartbeat = now + HEARTBEAT_SECONDS
            await asyncio.sleep(max(0, min(POLL_SECONDS, deadline - now, heartbeat - now)))
            if loop.time() >= deadline or await disconnected():
                return
            async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
                await authorize()
                status = await load()
    except (HTTPException, TimeoutError, BotoCoreError, ClientError):
        yield "event: unavailable\ndata: {}\n\n"
