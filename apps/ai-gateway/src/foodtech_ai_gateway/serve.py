"""Dedicated loopback mTLS listener for Business API -> AI Gateway calls."""

import os
import ssl

import uvicorn
from fastapi import FastAPI

from .claim_runtime import intake_factory
from .main import app, execution_status, external_confirm, external_preview, registry_conflict
from .registry import RegistryConflict


def main() -> None:
    cert = os.environ["FOODTECH_GATEWAY_SERVER_CERT"]
    key = os.environ["FOODTECH_GATEWAY_SERVER_KEY"]
    business_ca = os.environ["FOODTECH_GATEWAY_BUSINESS_CA"]
    if not all(os.path.isfile(path) for path in (cert, key, business_ca)):
        raise ValueError("mTLS certificate files are required")
    if not os.getenv("FOODTECH_AI_REGISTRY_TABLE"):
        raise ValueError("AI registry table is required")
    if not os.getenv("FOODTECH_AUTH_TABLE"):
        raise ValueError("authentication table is required")
    factory = intake_factory(os.environ)
    mode = os.getenv("FOODTECH_AI_CLAIM_INTAKE_ONLY", "false")
    if mode == "true":
        if factory is None:
            raise ValueError("the claim intake listener requires the queued intake")
        listener = FastAPI(docs_url=None, openapi_url=None, redoc_url=None, redirect_slashes=False)
        listener.add_exception_handler(RegistryConflict, registry_conflict)
        listener.add_api_route("/internal/ai/external/preview", external_preview, methods=["POST"], status_code=201)
        listener.add_api_route("/internal/ai/external/quotes/{quote_id}/confirm", external_confirm, methods=["POST"])
        listener.add_api_route("/internal/ai/executions/{execution_id}/status", execution_status, methods=["GET"])
    elif mode == "false":
        listener = app
    else:
        raise ValueError("invalid AI claim listener mode")
    listener.state.external_claim_intake_factory = factory
    listener.state.mtls_listener = True
    uvicorn.run(listener, host=os.getenv("FOODTECH_GATEWAY_BIND_HOST", "127.0.0.1"),
                port=int(os.getenv("FOODTECH_GATEWAY_PORT", "8443")),
                ssl_certfile=cert, ssl_keyfile=key, ssl_ca_certs=business_ca,
                ssl_cert_reqs=ssl.CERT_REQUIRED, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
