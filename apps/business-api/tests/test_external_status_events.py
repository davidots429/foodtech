import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from fastapi import HTTPException

from foodtech_business_api import ai, external_status_events
from foodtech_business_api.main import app

EXECUTION = str(UUID(int=1))


class ExternalStatusEventsTests(unittest.IsolatedAsyncioTestCase):
    async def test_resume_keeps_latest_status_with_heartbeat_and_no_extra_fields(self):
        status = external_status_events.ExternalStatus.model_validate({
            "execution_id": EXECUTION, "state": "PENDING", "provider_credential": "private",
        })
        terminal = status.model_copy(update={"state": "SUCCEEDED", "response_text": "line one\nevent: fake"})
        authorize, disconnected = AsyncMock(), AsyncMock(return_value=False)
        with patch.object(external_status_events, "HEARTBEAT_SECONDS", 0):
            frames = [item async for item in external_status_events.status_event_stream(
                initial=status, cursor="", authorize=authorize, load=AsyncMock(return_value=terminal),
                disconnected=disconnected,
            )]
        self.assertEqual(frames[0], "retry: 4000\n\n")
        self.assertIn(": heartbeat\n\n", frames)
        self.assertEqual(frames[-1], "event: complete\ndata: {}\n\n")
        self.assertNotIn("provider_credential", "".join(frames))
        final_snapshot = next(item for item in frames if '"state":"SUCCEEDED"' in item)
        self.assertEqual(json.loads(final_snapshot.splitlines()[2].removeprefix("data: "))["response_text"],
                         "line one\nevent: fake")
        cursor = final_snapshot.splitlines()[0].removeprefix("id: ")
        authorize.reset_mock()
        reconnect_frames = [item async for item in external_status_events.status_event_stream(
            initial=terminal, cursor=cursor, authorize=authorize, load=AsyncMock(), disconnected=disconnected,
        )]
        self.assertEqual(reconnect_frames, ["retry: 4000\n\n", "event: complete\ndata: {}\n\n"])
        authorize.assert_not_called()

    async def test_revocation_between_snapshot_and_emit_blocks_payload(self):
        sessions = AsyncMock(side_effect=[
            SimpleNamespace(subject="owner", epoch=5),
            SimpleNamespace(subject="owner", epoch=6),
        ])
        status = external_status_events.ExternalStatus(execution_id=EXECUTION, state="SUCCEEDED",
                                                       response_text="synthetic private result")
        lookup = AsyncMock(return_value=status)
        with patch.object(ai, "_session", sessions), patch.object(ai, "_external_execution_status", lookup):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get(f"/api/customer/ai/executions/{EXECUTION}/events")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.headers["Content-Type"].startswith("text/event-stream"))
        self.assertEqual(response.headers["X-Accel-Buffering"], "no")
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertIn("event: unavailable", response.text)
        self.assertNotIn(status.response_text, response.text)
        lookup.assert_awaited_once_with(EXECUTION, "owner")

    async def test_initial_unauthorized_session_never_reads_execution(self):
        lookup = AsyncMock()
        with patch.object(ai, "_session", side_effect=HTTPException(401)), \
             patch.object(ai, "_external_execution_status", lookup):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                response = await client.get(f"/api/customer/ai/executions/{EXECUTION}/events")
        self.assertEqual(response.status_code, 401)
        lookup.assert_not_called()
