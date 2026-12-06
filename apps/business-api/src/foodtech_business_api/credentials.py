"""Customer session BFF: forwards ciphertext, never an API key value."""

import os
import ssl
from urllib.parse import urlparse

import httpx
from cryptography import x509
from cryptography.exceptions import UnsupportedAlgorithm
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .auth import _csrf, _session
from .public_demo import require_demo_presenter
from foodtech_contracts.public_demo import public_demo_mode


router = APIRouter(prefix="/api/customer/credentials", tags=["credentials"])
PRIVATE_REGISTRATION_ORIGIN = "https://registration.ai-claim.foodtech.internal:8444"


class EncryptedCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1, max_length=32)
    key_version: str = Field(min_length=1, max_length=32)
    ciphertext_base64: str = Field(min_length=1, max_length=1024)


def _settings() -> tuple[str, str, str, str]:
    url = os.getenv("FOODTECH_REGISTRATION_URL", "")
    ca = os.getenv("FOODTECH_REGISTRATION_CA", "")
    cert = os.getenv("FOODTECH_BUSINESS_CLIENT_CERT", "")
    key = os.getenv("FOODTECH_BUSINESS_CLIENT_KEY", "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in {"127.0.0.1", "localhost"} or \
            parsed.path not in {"", "/"} or parsed.username or parsed.password or \
            parsed.query or parsed.fragment or \
            not all(os.path.isfile(path) for path in (ca, cert, key)):
        raise HTTPException(503, "자격증명 등록 서비스가 설정되지 않았습니다.")
    return url.rstrip("/"), ca, cert, key


def _client(ca: str, cert: str, key: str) -> httpx.AsyncClient:
    context = ssl.create_default_context(cafile=ca)
    context.load_cert_chain(certfile=cert, keyfile=key)
    return httpx.AsyncClient(verify=context, timeout=30, trust_env=False)


def _connection() -> tuple[str, httpx.AsyncClient]:
    mode = os.getenv("FOODTECH_PRIVATE_REGISTRATION_ENABLED", "false")
    if mode == "false":
        url, ca, cert, key = _settings()
        return url, _client(ca, cert, key)

    from .combi_read_delivery import CombiDeliverySettings, _context

    try:
        if (mode != "true" or os.getenv("FOODTECH_SERVICE") != "customer-core-business-api"
                or os.getenv("FOODTECH_STAGE") != "dev"):
            raise ValueError
        context = _context(CombiDeliverySettings(
            gateway_url=PRIVATE_REGISTRATION_ORIGIN,
            server_certificate=os.environ["FOODTECH_REGISTRATION_PINNED_SERVER_CERT"],
            broker_certificate=os.environ["FOODTECH_REGISTRATION_CORE_CLIENT_CERT"],
            broker_key=os.environ["FOODTECH_REGISTRATION_CORE_CLIENT_KEY"],
        ))
    except (KeyError, ValueError, OSError, x509.ExtensionNotFound, x509.DuplicateExtension, UnsupportedAlgorithm):
        raise HTTPException(503, "자격증명 등록 서비스가 설정되지 않았습니다.") from None
    return PRIVATE_REGISTRATION_ORIGIN, httpx.AsyncClient(
        verify=context, timeout=30, trust_env=False, follow_redirects=False,
    )


@router.get("/transfer-key")
async def transfer_key(request: Request, response: Response) -> dict:
    session = await _session(request, "customer")
    require_demo_presenter(session.subject)
    try:
        url, connection = _connection()
        async with connection as client:
            result = await client.get(f"{url}/internal/credentials/transfer-key")
            result.raise_for_status()
            response.headers["Cache-Control"] = "no-store"
            return result.json()
    except (httpx.HTTPError, ValueError, OSError):
        raise HTTPException(502, "전송 공개키를 읽지 못했습니다.") from None


@router.post("", status_code=201)
async def register(request: Request, body: EncryptedCredential, response: Response) -> dict:
    session = await _session(request, "customer")
    _csrf(request, session)
    require_demo_presenter(session.subject)
    if public_demo_mode() and body.provider != "openai":
        raise HTTPException(403, "EXTERNAL_DEMO_NOT_ALLOWED", headers={"Cache-Control": "no-store"})
    try:
        url, connection = _connection()
        async with connection as client:
            result = await client.post(f"{url}/internal/credentials",
                                       json={**body.model_dump(), "tenant_id": session.subject, "expected_epoch": session.epoch})
            result.raise_for_status()
            response.headers["Cache-Control"] = "no-store"
            return result.json()
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 409:
            raise HTTPException(409, "계정 상태가 변경되어 자격증명을 등록할 수 없습니다.") from None
        raise HTTPException(502, "자격증명 등록을 완료하지 못했습니다.") from None
    except (httpx.HTTPError, ValueError, OSError):
        raise HTTPException(502, "자격증명 등록을 완료하지 못했습니다.") from None
