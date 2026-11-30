"""One internal operation for preparing the caller's authenticated identity link."""

import asyncio
import hmac
import json
import re

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect

from .identity_vault import IdentityVaultConflict
from .subject_identity import valid_subject


ROUTE = "/internal/identity/link"
CLIENT_URI = "urn:foodtech:service:customer-core-identity-link"
PEER_STATE = "foodtech_identity_link_peer_sha256"
NO_STORE = {"Cache-Control": "no-store"}
MAX_BODY = 512
_EPOCH = re.compile(r"0|[1-9][0-9]{0,18}")


def _parse_epoch(value):
    if not _EPOCH.fullmatch(value):
        raise ValueError("invalid identity epoch")
    return int(value)


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate identity field")
    return fields


async def _request_body(request):
    if request.headers.get("content-type") != "application/json":
        raise ValueError("invalid identity content type")
    raw = bytearray()
    async with asyncio.timeout(3):
        async for part in request.stream():
            if len(raw) + len(part) > MAX_BODY:
                raise ValueError("identity request exceeded its limit")
            raw.extend(part)
    data = json.loads(raw.decode("utf-8"), parse_int=_parse_epoch, object_pairs_hook=_unique_fields)
    if (type(data) is not dict or set(data) != {"subject", "epoch"}
            or not valid_subject(data["subject"]) or type(data["epoch"]) is not int
            or not 0 <= data["epoch"] < 2**63 - 1):
        raise ValueError("invalid identity request")
    return data["subject"], data["epoch"]


def _failure(status, reason):
    return JSONResponse({"detail": reason}, status_code=status, headers=NO_STORE)


def build_app(*, pin, identity):
    if type(pin) is not str or not re.fullmatch(r"[a-f0-9]{64}", pin):
        raise ValueError("identity link requires the exact client certificate pin")
    app = FastAPI(docs_url=None, openapi_url=None, redoc_url=None, redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def route_unavailable(_request, error):
        return _failure(error.status_code, "IDENTITY_LINK_ROUTE_UNAVAILABLE")

    @app.post(ROUTE, status_code=204)
    async def ensure_link(request: Request):
        state = request.scope.get("state")
        peer = state.get(PEER_STATE) if type(state) is dict else None
        if (request.scope.get("scheme") != "https" or type(peer) is not str
                or not hmac.compare_digest(peer, pin)):
            return _failure(401, "IDENTITY_LINK_PEER_UNAVAILABLE")
        if request.scope.get("raw_path") != ROUTE.encode("ascii") or request.scope.get("query_string"):
            return _failure(404, "IDENTITY_LINK_ROUTE_UNAVAILABLE")
        try:
            subject, epoch = await _request_body(request)
        except (ValueError, TimeoutError, ClientDisconnect, RecursionError):
            return _failure(422, "IDENTITY_LINK_REQUEST_INVALID")
        try:
            await asyncio.to_thread(identity.ensure_linked, authenticated_subject=subject, expected_epoch=epoch)
        except IdentityVaultConflict:
            return _failure(409, "IDENTITY_LINK_CONFLICT")
        except (ClientError, BotoCoreError, ValueError, TypeError, KeyError, ArithmeticError):
            return _failure(503, "IDENTITY_LINK_UNAVAILABLE")
        return Response(status_code=204, headers=NO_STORE)

    return app
