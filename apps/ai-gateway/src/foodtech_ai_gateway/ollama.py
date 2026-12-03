"""Bounded calls to the local Ollama generation API."""

from dataclasses import dataclass
import json
from urllib.parse import urlparse

import httpx

from foodtech_contracts.recommendation_output import combi_recommendation_schema

from .customer_chat_inference import (
    CHAT_SYSTEM, MODEL as CUSTOMER_CHAT_MODEL, CustomerChatInferenceTLS, customer_chat_history,
)
from .tonkatsu_ollama_tls import TonkatsuInferenceTLS

TONKATSU_INFERENCE_MODEL = "llama3.1:8b"
OLLAMA_OPTIONS = {"num_ctx": 4096, "num_predict": 128}


def _request_options(body: dict) -> dict:
    """Allow room for an exact Combi pan list without widening other model calls."""
    schema = body.get("format")
    if not isinstance(schema, dict) or body.get("model") != "llama3.1:8b":
        return OLLAMA_OPTIONS
    try:
        fields = schema["properties"]
        positions = fields["pan_positions"]
        pans = positions["maxItems"]
        racks = positions["items"]["properties"]["rack"]["maximum"]
        if "effective_water_ratio" in fields:
            assumed = combi_recommendation_schema("RICE", rack_count=racks, pan_count=pans, humidity_available=True)
        else:
            assumed = combi_recommendation_schema(
                "MACKEREL", rack_count=racks, pan_count=pans,
                humidity_available=fields["transition_duration_seconds"]["minimum"] != 180,
            )
        if json.dumps(schema, sort_keys=True, separators=(",", ":")) != json.dumps(
            assumed, sort_keys=True, separators=(",", ":")
        ):
            return OLLAMA_OPTIONS
    except (KeyError, TypeError, ValueError, RecursionError):
        return OLLAMA_OPTIONS
    # Each additional position has two keys, separators and bounded integers.
    return {**OLLAMA_OPTIONS, "num_predict": OLLAMA_OPTIONS["num_predict"] + 18 * pans}


class OllamaFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class OllamaResult:
    text: str
    prompt_tokens: int | None
    output_tokens: int | None


class OllamaClient:
    def __init__(self, base_url: str = "http://127.0.0.1:11434", *, timeout: float = 180,
                 transport: httpx.AsyncBaseTransport | None = None,
                 private_tls: TonkatsuInferenceTLS | CustomerChatInferenceTLS | None = None):
        self.verify = True
        self.private = private_tls is not None
        self.customer_chat_relay = isinstance(private_tls, CustomerChatInferenceTLS)
        if private_tls is not None:
            if transport is not None:
                raise ValueError("private inference requires the native TLS transport")
            self.verify = private_tls.context(base_url)
        else:
            parsed = urlparse(base_url)
            if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"} or \
                    parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
                raise ValueError("Ollama must be bound to the local loopback address")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.transport = transport

    async def generate(self, model_id: str, prompt: str) -> OllamaResult:
        return await self._request("generate", {"model": model_id, "prompt": prompt}, chat=False)

    async def chat(self, model_id: str, messages: list[dict]) -> OllamaResult:
        return await self._request("chat", {"model": model_id, "messages": [
            {"role": "system", "content": CHAT_SYSTEM}, *messages]}, chat=True)

    async def structured_chat(self, model_id: str, messages: list[dict], schema: dict) -> OllamaResult:
        """Request a schema-constrained reply; the caller must still validate it."""
        return await self._request("chat", {"model": model_id, "messages": messages,
                                             "format": schema}, chat=True)

    async def _request(self, endpoint: str, body: dict, *, chat: bool) -> OllamaResult:
        if self.customer_chat_relay:
            if (endpoint != "chat" or set(body) != {"model", "messages"}
                    or body["model"] != CUSTOMER_CHAT_MODEL or not customer_chat_history(body["messages"])):
                raise OllamaFailure("OLLAMA_PRIVATE_REQUEST_INVALID")
        elif self.private and (endpoint != "chat" or not isinstance(body.get("format"), dict)
                               or body.get("model") != TONKATSU_INFERENCE_MODEL):
            raise OllamaFailure("OLLAMA_PRIVATE_REQUEST_INVALID")
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False,
                                         transport=self.transport, verify=self.verify, follow_redirects=False) as client:
                async with client.stream(
                    "POST", f"{self.base_url}/api/{endpoint}", headers={"Accept-Encoding": "identity"},
                    json={**body, "stream": False, "options": OLLAMA_OPTIONS if self.private else _request_options(body)},
                ) as response:
                    if self.customer_chat_relay and response.status_code == 504:
                        raise OllamaFailure("OLLAMA_TIMEOUT")
                    response.raise_for_status()
                    if self.customer_chat_relay and (
                        response.headers.get("Cache-Control") != "no-store"
                        or response.headers.get("Content-Type", "").split(";", 1)[0] != "application/json"
                    ):
                        raise OllamaFailure("OLLAMA_RESPONSE_INVALID")
                    if self.private and response.headers.get("Content-Encoding", "identity") != "identity":
                        raise OllamaFailure("OLLAMA_RESPONSE_INVALID")
                    payload = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(payload) + len(chunk) > 131072:
                            raise OllamaFailure("OLLAMA_RESPONSE_TOO_LARGE")
                        payload.extend(chunk)
            value = json.loads(payload)
            message = value.get("message") if isinstance(value, dict) and chat else None
            text = message.get("content") if isinstance(message, dict) else value.get("response") if isinstance(value, dict) and not chat else None
            if not isinstance(value, dict) or value.get("done") is not True or \
                    (chat and (not isinstance(message, dict) or message.get("role") != "assistant")) or \
                    not isinstance(text, str):
                raise OllamaFailure("OLLAMA_RESPONSE_INVALID")
            if len(text.encode("utf-8")) > 16384:
                raise OllamaFailure("OLLAMA_RESPONSE_TOO_LARGE")
            return OllamaResult(text, value.get("prompt_eval_count"), value.get("eval_count"))
        except httpx.TimeoutException as error:
            raise OllamaFailure("OLLAMA_TIMEOUT") from error
        except httpx.ConnectError as error:
            raise OllamaFailure("OLLAMA_UNAVAILABLE") from error
        except httpx.HTTPStatusError as error:
            raise OllamaFailure("OLLAMA_HTTP_ERROR") from error
        except httpx.RequestError as error:
            raise OllamaFailure("OLLAMA_TRANSPORT_ERROR") from error
        except (ValueError, TypeError) as error:
            raise OllamaFailure("OLLAMA_RESPONSE_INVALID") from error
