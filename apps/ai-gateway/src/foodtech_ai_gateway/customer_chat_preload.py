"""Preload and verify the approved resident model for the managed relay."""

import asyncio
import json

import httpx

from .customer_chat_inference import MODEL, PORT
from .ollama import OLLAMA_OPTIONS

OLLAMA_ORIGIN = "http://127.0.0.1:11434"
# The reviewed baked manifest wraps this exact registry manifest. Ollama can
# report the digest of either representation for the same installed model.
# Keep these pins aligned with infra/containers/prepare_tonkatsu_ollama_context.py.
MODEL_REGISTRY_MANIFEST_SHA256 = "46e0c10c039e019119339687c3c1757cc81b9da49709a3b3924863ba87ca666e"
MODEL_BAKED_MANIFEST_SHA256 = "3fc95d284915704cf140b825abf5150af0d32fde95f55c081c9602d49d4547c0"
MODEL_MANIFEST_DIGESTS = frozenset((MODEL_REGISTRY_MANIFEST_SHA256, MODEL_BAKED_MANIFEST_SHA256))
STARTUP_SECONDS = 55
HEALTH_SECONDS = 3
MAX_RESPONSE_BYTES = 16384


class PreloadUnavailable(RuntimeError):
    pass


async def _json_response(client, method, path, **kwargs):
    async with client.stream(method, path, **kwargs) as response:
        if (response.status_code != 200
                or response.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"
                or response.headers.get("Content-Encoding", "identity") != "identity"):
            raise PreloadUnavailable("Ollama residency response unavailable")
        body = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=MAX_RESPONSE_BYTES):
            if len(body) + len(chunk) > MAX_RESPONSE_BYTES:
                raise PreloadUnavailable("Ollama residency response too large")
            body.extend(chunk)
    return json.loads(body)


async def _verify_residency(client):
    status = await _json_response(client, "GET", "/api/ps")
    models = status.get("models") if isinstance(status, dict) else None
    if not isinstance(models, list) or len(models) != 1:
        raise PreloadUnavailable("approved Ollama model is not resident")
    model = models[0]
    if (not isinstance(model, dict) or model.get("name") != MODEL or model.get("model") != MODEL
            or not isinstance(model.get("digest"), str) or model["digest"] not in MODEL_MANIFEST_DIGESTS
            or type(model.get("context_length")) is not int
            or model["context_length"] != OLLAMA_OPTIONS["num_ctx"]):
        raise PreloadUnavailable("approved Ollama model is not resident")


def _ollama_client(transport=None):
    return httpx.AsyncClient(
        base_url=OLLAMA_ORIGIN, trust_env=False, follow_redirects=False,
        headers={"Accept-Encoding": "identity"}, transport=transport, timeout=None,
    )


async def preload_customer_chat_model(*, transport=None):
    try:
        async with asyncio.timeout(STARTUP_SECONDS), _ollama_client(transport) as client:
            result = await _json_response(
                client, "POST", "/api/chat",
                json={"model": MODEL, "messages": [], "stream": False, "keep_alive": -1,
                      "options": OLLAMA_OPTIONS},
            )
            if (not isinstance(result, dict) or result.get("done") is not True
                    or result.get("done_reason") != "load" or result.get("model") != MODEL):
                raise PreloadUnavailable("Ollama did not acknowledge the model preload")
            await _verify_residency(client)
    except (TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        raise PreloadUnavailable("Ollama model preload failed") from None


async def check_customer_chat_readiness(*, transport=None):
    try:
        async with asyncio.timeout(HEALTH_SECONDS), _ollama_client(transport) as client:
            await _verify_residency(client)
            _, writer = await asyncio.open_connection("127.0.0.1", PORT)
            writer.close()
            await writer.wait_closed()
    except (OSError, TimeoutError, httpx.HTTPError, ValueError, RecursionError):
        raise PreloadUnavailable("Ollama relay is not ready") from None


if __name__ == "__main__":
    try:
        asyncio.run(check_customer_chat_readiness())
    except PreloadUnavailable as error:
        raise SystemExit(str(error)) from None
