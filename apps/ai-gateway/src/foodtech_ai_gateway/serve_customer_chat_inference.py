"""Peer-pinned local Ollama relay for general customer chat on a role-free host."""

import asyncio
import hmac
import json
import os
import ssl

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
import uvicorn

from .combi_tls import client_leaf_pin, pinned_http_protocol
from .customer_chat_inference import MAX_REQUEST_BYTES, MODEL, PORT, PREFIX, customer_chat_history
from .customer_chat_preload import PreloadUnavailable, preload_customer_chat_model
from .ollama import OLLAMA_OPTIONS, OllamaClient, OllamaFailure

CLIENT_URI = "urn:foodtech:service:customer-chat-gateway-inference"
PEER_STATE = "customer_chat_gateway_inference_peer"
NO_STORE = {"Cache-Control": "no-store"}
CREDENTIAL_ENV = (
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
    "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_ROLE_ARN", "AWS_PROFILE", "AWS_DEFAULT_PROFILE",
    "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE",
)


def inference_server_config(*, server_cert, server_key, client_ca, client_certificate,
                            host="127.0.0.1", port=PORT, ollama=None):
    if not host or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid inference listener address")
    pin = client_leaf_pin(client_certificate, client_uri=CLIENT_URI)
    loopback = ollama if ollama is not None else OllamaClient(timeout=75)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)

    @app.post("/api/chat")
    async def chat(request: Request):
        peer = request.scope.get("state", {}).get(PEER_STATE)
        if request.url.scheme != "https" or not isinstance(peer, str) or not hmac.compare_digest(peer, pin):
            raise HTTPException(401, "inference peer unavailable", headers=NO_STORE)
        if (request.scope.get("query_string") or request.headers.get("Content-Encoding", "identity") != "identity"
                or request.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"):
            raise HTTPException(400, "inference request unavailable", headers=NO_STORE)
        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > MAX_REQUEST_BYTES:
                        raise HTTPException(413, "inference request too large", headers=NO_STORE)
                    raw.extend(chunk)
            body = json.loads(raw)
            if (type(body) is not dict or set(body) != {"model", "messages", "stream", "options"}
                    or body["model"] != MODEL or body["stream"] is not False
                    or body["options"] != OLLAMA_OPTIONS
                    or any(type(item) is not int for item in body["options"].values())
                    or not customer_chat_history(body["messages"])):
                raise ValueError
        except (ValueError, RecursionError):
            raise HTTPException(400, "inference request unavailable", headers=NO_STORE) from None
        except TimeoutError:
            raise HTTPException(408, "inference request timed out", headers=NO_STORE) from None
        try:
            async with asyncio.timeout(78):
                # The loopback client supplies its own fixed system message.
                result = await loopback.chat(MODEL, body["messages"][1:])
        except TimeoutError:
            raise HTTPException(504, "local inference timed out", headers=NO_STORE) from None
        except OllamaFailure as error:
            if error.code == "OLLAMA_TIMEOUT":
                raise HTTPException(504, "local inference timed out", headers=NO_STORE) from None
            raise HTTPException(502, "local inference unavailable", headers=NO_STORE) from None
        return JSONResponse({"done": True, "message": {"role": "assistant", "content": result.text},
                             "prompt_eval_count": _token_count(result.prompt_tokens),
                             "eval_count": _token_count(result.output_tokens)}, headers=NO_STORE)

    config = uvicorn.Config(
        app, host=host, port=port, http=pinned_http_protocol(pin, state_key=PEER_STATE),
        ws="none", ssl_version=ssl.PROTOCOL_TLS_SERVER, ssl_certfile=server_cert,
        ssl_keyfile=server_key, ssl_ca_certs=client_ca, ssl_cert_reqs=ssl.CERT_REQUIRED,
        proxy_headers=False, access_log=False, log_level="error",
    )
    config.load()
    if config.ssl is None or config.ssl.verify_mode != ssl.CERT_REQUIRED or config.ssl.keylog_filename is not None:
        raise ValueError("customer chat inference requires native mutual TLS")
    return config


def _token_count(value):
    return value if type(value) is int and 0 <= value < 2**31 else None


def main() -> None:
    if os.getenv(PREFIX + "ENABLED") != "true":
        raise ValueError("customer chat inference listener disabled")
    if any(os.getenv(name) for name in CREDENTIAL_ENV):
        raise ValueError("customer chat inference requires a role-free host")
    if os.getenv(PREFIX + "PORT", str(PORT)) != str(PORT):
        raise ValueError("customer chat inference requires its dedicated port")
    config = inference_server_config(
        server_cert=os.environ[PREFIX + "SERVER_CERT"],
        server_key=os.environ[PREFIX + "SERVER_KEY"],
        client_ca=os.environ[PREFIX + "CLIENT_CA"],
        client_certificate=os.environ[PREFIX + "CLIENT_CERT"],
        host=os.getenv(PREFIX + "BIND_HOST", "127.0.0.1"),
    )
    if os.getenv(PREFIX + "PRELOAD_ENABLED") == "true":
        try:
            asyncio.run(preload_customer_chat_model())
        except PreloadUnavailable as error:
            raise SystemExit(str(error)) from None
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
