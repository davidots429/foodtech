"""Bounded LiteLLM calls with per-request keys and no provider error text."""

import asyncio
import math
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal

from foodtech_contracts.inference_limits import external_output_tokens

import httpx
from openai import (
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    DefaultAsyncHttpxClient,
    RateLimitError,
)


_PROVIDER_ENDPOINTS = {
    "openai": ("openai", "https://api.openai.com/v1"),
    "anthropic": ("anthropic", "https://api.anthropic.com/v1/messages"),
    "google": ("gemini", "https://generativelanguage.googleapis.com"),
}
_TIMEOUT = 180


class ProviderFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProviderResult:
    text: str
    actual_cost_usd: Decimal
    prompt_tokens: int | None
    output_tokens: int | None


@asynccontextmanager
async def _provider_client(base: str, key: str, *, use_openai_sdk: bool):
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    host = httpx.URL(base).host
    sent = False

    async def check_request(request):
        nonlocal sent
        url = request.url
        if (sent or request.method != "POST" or url.scheme != "https" or url.host != host
                or url.port not in (None, 443) or url.userinfo):
            raise ProviderFailure("PROVIDER_CALL_FAILED")
        sent = True

    hooks = {"request": [check_request]}
    if use_openai_sdk:
        transport = DefaultAsyncHttpxClient(
            trust_env=False, follow_redirects=False, event_hooks=hooks, timeout=_TIMEOUT,
        )
        async with AsyncOpenAI(
            api_key=key, base_url=base, http_client=transport, timeout=_TIMEOUT, max_retries=0,
        ) as client:
            yield client
    else:
        handler = AsyncHTTPHandler(
            timeout=_TIMEOUT, event_hooks=hooks, follow_redirects=False,
            transport=httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0),
        )
        try:
            yield handler
        finally:
            await handler.close()


class LiteLLMProvider:
    async def generate(self, provider: str, model_id: str, prompt: str,
                       api_key: bytearray) -> ProviderResult:
        if provider not in _PROVIDER_ENDPOINTS or not model_id or \
                "/" in model_id or len(model_id) > 128:
            raise ProviderFailure("PROVIDER_MODEL_INVALID")
        # The model catalog is pinned to the installed package. Startup must not
        # make an unapproved extra request to GitHub for cost metadata.
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        import litellm
        from litellm.llms.vertex_ai.common_utils import get_gemini_url
        from litellm.responses.bridge_check import responses_api_bridge_check

        litellm.suppress_debug_info = True
        litellm.turn_off_message_logging = True
        prefix, base = _PROVIDER_ENDPOINTS[provider]
        try:
            key = api_key.decode("utf-8")
            if not key:
                raise ProviderFailure("PROVIDER_AUTH_FAILED")
            if provider == "google":
                # LiteLLM appends the model path to an explicit Gemini base.
                default_url, _ = get_gemini_url("chat", model_id, False)
                version = httpx.URL(default_url).path.split("/")[1]
                base = f"{base}/{version}"
            model_info, _ = responses_api_bridge_check(model_id, prefix, api_base=base)
            # Transport timeouts apply to individual I/O operations. Bound the
            # complete request as well so a slow response cannot use the SQS lease.
            async with asyncio.timeout(_TIMEOUT), _provider_client(
                base, key, use_openai_sdk=provider == "openai",
            ) as client:
                if provider == "openai" and model_info.get("mode") == "responses":
                    # Responses-only models use the same guarded OpenAI SDK client.
                    response = await client.responses.create(
                        model=model_id, input=prompt, max_output_tokens=external_output_tokens(provider), store=False,
                    )
                    if response.status != "completed" or response.usage is None:
                        raise ProviderFailure("PROVIDER_RESPONSE_INVALID")
                    text = response.output_text
                    prompt_tokens = response.usage.input_tokens
                    output_tokens = response.usage.output_tokens
                    cost = litellm.completion_cost(
                        completion_response=response.model_dump(mode="json", exclude_none=True),
                        call_type="aresponses", model=response.model, custom_llm_provider="openai",
                    )
                else:
                    response = await litellm.acompletion(
                        model=f"{prefix}/{model_id}", messages=[{"role": "user", "content": prompt}],
                        api_key=key, api_base=base, client=client, timeout=_TIMEOUT, num_retries=0,
                        max_tokens=external_output_tokens(provider), stream=False, no_log=True,
                    )
                    text = response.choices[0].message.content
                    usage = getattr(response, "usage", None)
                    prompt_tokens = getattr(usage, "prompt_tokens", None)
                    output_tokens = getattr(usage, "completion_tokens", None)
                    cost = litellm.completion_cost(completion_response=response)
            if not isinstance(text, str) or not text or len(text.encode("utf-8")) > 16384:
                raise ProviderFailure("PROVIDER_RESPONSE_INVALID")
            if cost is None or not math.isfinite(cost) or cost < 0:
                raise ProviderFailure("PROVIDER_COST_UNAVAILABLE")
            return ProviderResult(text, Decimal(str(cost)), prompt_tokens, output_tokens)
        except ProviderFailure:
            raise
        except (litellm.AuthenticationError, AuthenticationError):
            raise ProviderFailure("PROVIDER_AUTH_FAILED") from None
        except (litellm.RateLimitError, RateLimitError):
            raise ProviderFailure("PROVIDER_RATE_LIMITED") from None
        except (TimeoutError, litellm.Timeout, APITimeoutError):
            raise ProviderFailure("PROVIDER_TIMEOUT") from None
        except Exception:
            raise ProviderFailure("PROVIDER_CALL_FAILED") from None
