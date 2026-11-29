"""Private mTLS transport used only by the customer Core chat route."""

import asyncio
from dataclasses import dataclass
import json
import ssl
from uuid import UUID

from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from fastapi import HTTPException
import httpx

from .combi_read_delivery import CombiDeliverySettings, _context

ORIGIN = "https://chat-gateway.ai-claim.foodtech.internal:8449"
PREFIX = "FOODTECH_CUSTOMER_CHAT_"


@dataclass(frozen=True, repr=False)
class CustomerLocalChat:
    tls: ssl.SSLContext

    @classmethod
    def configured(cls, env):
        if env.get(PREFIX + "ENABLED", "false") == "false":
            return None
        if env.get(PREFIX + "ENABLED") != "true" or env.get(PREFIX + "URL") != ORIGIN:
            raise ValueError("customer chat requires the dedicated Gateway origin")
        try:
            material = CombiDeliverySettings(
                ORIGIN, env[PREFIX + "SERVER_CERT"], env[PREFIX + "CLIENT_CERT"], env[PREFIX + "CLIENT_KEY"])
            return cls(_context(material))
        except (KeyError, ValueError, OSError, x509.ExtensionNotFound, x509.DuplicateExtension, UnsupportedAlgorithm):
            raise ValueError("customer chat TLS material unavailable") from None

    async def invoke(self, *, subject, epoch, messages, transport=None):
        if type(epoch) is not int or not 0 <= epoch < 2**63:
            raise HTTPException(503, "AI_TEMPORARILY_UNAVAILABLE")
        identity = {"tenant_id": subject, "auth_epoch": epoch}
        try:
            async with asyncio.timeout(107), httpx.AsyncClient(
                verify=self.tls, timeout=httpx.Timeout(101, connect=3), trust_env=False, follow_redirects=False,
                transport=transport,
            ) as client:
                created = await _post(client, "/internal/ai/executions", identity, expected_status=201)
                execution_id = str(UUID(created["execution_id"]))
                if created.get("state") != "PENDING" or execution_id != created["execution_id"]:
                    raise ValueError("invalid chat execution reference")
                outcome = await _post(client, f"/internal/ai/executions/{execution_id}/invoke",
                                      {**identity, "messages": messages}, expected_status=200)
                if (outcome.get("execution_id") != execution_id
                        or outcome.get("state") not in {"SUCCEEDED", "FAILED", "INDETERMINATE"}):
                    raise ValueError("invalid chat result")
                return outcome
        except TimeoutError:
            raise HTTPException(504, "AI_TEMPORARILY_UNAVAILABLE") from None
        except (httpx.HTTPError, KeyError, TypeError, ValueError, OSError):
            raise HTTPException(502, "AI_GATEWAY_ERROR") from None


async def _post(client, path, body, *, expected_status):
    async with client.stream("POST", ORIGIN + path, json=body,
                             headers={"Accept-Encoding": "identity"}) as response:
        if (response.headers.get("Cache-Control") != "no-store"
                or response.headers.get("Content-Encoding", "identity") != "identity"
                or response.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"):
            raise ValueError("invalid chat response")
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > 24576:
                raise ValueError("oversized chat response")
            raw.extend(chunk)
        data = json.loads(raw)
        if type(data) is not dict:
            raise ValueError("invalid chat response")
        if response.status_code == expected_status:
            return data
        detail = data.get("detail")
        if response.status_code == 403 and detail == "LIMIT_EXCEEDED":
            raise HTTPException(429, "AI_USAGE_LIMIT_UNAVAILABLE")
        if (response.status_code == 403 and isinstance(detail, str) and detail in {
                "LOCAL_MODEL_REQUIRED", "LOCAL_MODEL_UNAVAILABLE", "MODEL_NOT_ACTIVE",
                "MODEL_CONFIGURATION_INVALID"}):
            raise HTTPException(503, "AI_MODEL_UNAVAILABLE")
        if response.status_code == 409 or detail == "EXECUTION_CONFLICT_OR_LIMIT_EXCEEDED":
            raise HTTPException(503, "AI_TEMPORARILY_UNAVAILABLE")
        raise ValueError("chat Gateway rejected request")
