"""Customer-only private mTLS listener for general local chat."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import hmac
import os
import ssl
from uuid import UUID, uuid4

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import Field, model_validator

from .combi_tls import client_leaf_pin, pinned_http_protocol
from .customer_chat_inference import CustomerChatInferenceTLS, MODEL, PREFIX as INFERENCE_PREFIX
from .main import ChatMessage, InvokeExecution, RecipeScopeRequest, _trial_limits, registry_conflict
from .ollama import OllamaClient
from .policy import Caller, Execution, Feature
from .registry import DynamoRegistry, RegistryConflict
from .service import GatewayService

CLIENT_URI = "urn:foodtech:service:customer-core-local-chat"
PEER_STATE = "customer_chat_peer"
PREFIX = "FOODTECH_CUSTOMER_CHAT_"
NO_STORE = {"Cache-Control": "no-store"}


class NewChat(RecipeScopeRequest):
    auth_epoch: int = Field(strict=True, ge=0, lt=2**63)


class RunChat(NewChat):
    messages: list[ChatMessage] = Field(min_length=1, max_length=5)

    @model_validator(mode="after")
    def validate_history(self):
        InvokeExecution(tenant_id=self.tenant_id, messages=self.messages)
        return self


def _chat_service(_request: Request) -> GatewayService:
    table = os.getenv("FOODTECH_AI_REGISTRY_TABLE", "")
    if not table:
        raise HTTPException(503, "AI registry is not configured", headers=NO_STORE)
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    return GatewayService(DynamoRegistry(table, period, local_models={MODEL}, customer_chat_only=True))


def build_app(pin, *, ollama, service_factory=_chat_service, trial_limits=_trial_limits):
    app = FastAPI(docs_url=None, openapi_url=None, redoc_url=None, redirect_slashes=False)
    app.add_exception_handler(RegistryConflict, registry_conflict)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, _error):
        return JSONResponse({"detail": "CHAT_REQUEST_INVALID"}, status_code=422, headers=NO_STORE)

    async def require_peer(request: Request) -> None:
        peer = request.scope.get("state", {}).get(PEER_STATE)
        if (request.url.scheme != "https" or not isinstance(peer, str) or not hmac.compare_digest(peer, pin)
                or request.scope.get("query_string")):
            raise HTTPException(401, "CHAT_PEER_UNAVAILABLE", headers=NO_STORE)

    @app.post("/internal/ai/executions", dependencies=[Depends(require_peer)])
    async def create(request: Request, body: NewChat):
        service = service_factory(request)
        trial = trial_limits()
        if trial is not None:
            await asyncio.to_thread(service.registry.ensure_trial_tenant_limit, body.tenant_id, *trial,
                                    expected_epoch=body.auth_epoch)
        execution_id = str(uuid4())
        execution = Execution(execution_id, body.tenant_id, Feature.GENERAL_GUIDE,
                              MODEL, None, "CUSTOMER", Decimal("0"), chat_auth_epoch=body.auth_epoch)
        await asyncio.to_thread(service.registry.create_execution, execution)
        return JSONResponse({"execution_id": execution_id, "state": "PENDING"}, status_code=201, headers=NO_STORE)

    @app.post("/internal/ai/executions/{execution_id}/invoke", dependencies=[Depends(require_peer)])
    async def invoke(request: Request, execution_id: UUID, body: RunChat):
        result = await service_factory(request).execute_local(
            Caller("business-api", body.tenant_id), str(execution_id), None, ollama,
            messages=[message.model_dump() for message in body.messages], chat_auth_epoch=body.auth_epoch)
        if result.state == "DENIED":
            raise HTTPException(403, result.error_code, headers=NO_STORE)
        return JSONResponse({"execution_id": result.execution_id, "state": result.state,
                             "response_text": result.response_text, "error_code": result.error_code},
                            headers=NO_STORE)

    return app


def server_config(*, server_cert, server_key, client_ca, client_certificate, ollama, host, port,
                  service_factory=_chat_service, trial_limits=_trial_limits):
    pin = client_leaf_pin(client_certificate, client_uri=CLIENT_URI)
    config = uvicorn.Config(
        build_app(pin, ollama=ollama, service_factory=service_factory, trial_limits=trial_limits),
        host=host, port=port, http=pinned_http_protocol(pin, state_key=PEER_STATE),
        ws="none", ssl_version=ssl.PROTOCOL_TLS_SERVER, ssl_certfile=server_cert,
        ssl_keyfile=server_key, ssl_ca_certs=client_ca, ssl_cert_reqs=ssl.CERT_REQUIRED,
        proxy_headers=False, access_log=False, log_level="error",
    )
    config.load()
    if config.ssl is None or config.ssl.verify_mode != ssl.CERT_REQUIRED or config.ssl.keylog_filename is not None:
        raise ValueError("customer chat listener requires native mutual TLS")
    return config


def configured_ollama(env, bind_host):
    origin = env.get(INFERENCE_PREFIX + "ORIGIN")
    credential_names = ("SERVER_CERT", "CLIENT_CERT", "CLIENT_KEY")
    if (origin is None and bind_host in {"127.0.0.1", "localhost"}
            and not any(INFERENCE_PREFIX + name in env for name in credential_names)):
        return OllamaClient(timeout=85)
    if not origin or not all(env.get(INFERENCE_PREFIX + name) for name in credential_names):
        raise ValueError("customer chat Gateway requires the private inference endpoint")
    tls = CustomerChatInferenceTLS(*(env[INFERENCE_PREFIX + name] for name in credential_names))
    return OllamaClient(origin, timeout=85, private_tls=tls)


def main():
    if (os.getenv(PREFIX + "ENABLED") != "true" or os.getenv("FOODTECH_STAGE") != "dev"
            or os.getenv("FOODTECH_AI_REGISTRY_TABLE") != "foodtech-ai-execution-registry-dev"
            or os.getenv("FOODTECH_AUTH_TABLE") != "foodtech-auth-sessions-dev"
            or os.getenv("FOODTECH_PRINCIPAL_PROVISIONING_ENABLED") != "true"
            or os.getenv("FOODTECH_CREDENTIAL_VAULT_TABLE") or os.getenv("FOODTECH_CREDENTIAL_KMS_KEY_ARNS")):
        raise ValueError("customer chat requires the dedicated development Gateway settings")
    host = os.getenv(PREFIX + "BIND_HOST", "127.0.0.1")
    ollama = configured_ollama(os.environ, host)
    config = server_config(
        server_cert=os.environ[PREFIX + "SERVER_CERT"], server_key=os.environ[PREFIX + "SERVER_KEY"],
        client_ca=os.environ[PREFIX + "CLIENT_CA"], client_certificate=os.environ[PREFIX + "CLIENT_CERT"],
        ollama=ollama, host=host,
        port=int(os.getenv(PREFIX + "PORT", "8449")),
    )
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
