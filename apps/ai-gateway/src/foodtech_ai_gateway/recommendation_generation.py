"""Internal structured generation; callers must authorize and account for each call.

There is deliberately no public endpoint here. Evidence, baselines and context
must come from trusted, tenant-scoped records, not from a model or browser.
"""
import json
from collections.abc import Awaitable, Callable

from foodtech_contracts.combi_recommendation import CombiBaseline, fields as combi_fields
from foodtech_contracts.recommendation_guard import Evidence
from foodtech_contracts.recommendation_output import (
    JeyukBaseline, TonkatsuBaseline, fixed_recommendation_schema, recommendation_schema, validate,
)

MAX_ATTEMPTS = 3
_SYSTEM = ("합성 조리 권고 초안을 JSON으로만 작성하세요. 누락된 근거를 추정하지 마세요. "
           "제안은 운영자 검토 대상이며 안전 승인이나 장비 제어가 아닙니다.")
_FIXED_FEATURES = {TonkatsuBaseline: "TONKATSU", JeyukBaseline: "JEYUK"}


def tonkatsu_model_request(messages, schema) -> bool:
    return (
        schema == fixed_recommendation_schema("TONKATSU")
        and isinstance(messages, list) and len(messages) == 2
        and messages[0] == {"role": "system", "content": _SYSTEM}
        and isinstance(messages[1], dict) and set(messages[1]) == {"role", "content"}
        and messages[1]["role"] == "user" and isinstance(messages[1]["content"], str)
        and len(messages[1]["content"].encode("utf-8")) <= 8192
    )


async def generate_candidate(
    invoke: Callable[[list[dict], dict], Awaitable[str]], *, evidence: Evidence,
    baseline: TonkatsuBaseline | JeyukBaseline | CombiBaseline, context: dict,
) -> dict:
    """Validate evidence and each response; retry malformed responses at most twice.

    The invoking service must enforce feature/tier consent and reserve usage for
    every provider request. A rejected or indeterminate candidate is never retried.
    """
    is_combi = type(baseline) is CombiBaseline
    feature = _FIXED_FEATURES.get(type(baseline))
    if (not is_combi and feature is None) or not isinstance(evidence, Evidence) or not isinstance(context, dict):
        raise ValueError("trusted recommendation inputs required")
    fixed_schema = None if is_combi else fixed_recommendation_schema(feature)
    fields = combi_fields(baseline.menu) if is_combi else fixed_schema["properties"]
    # Probe the same guard with syntactically valid placeholders. Only its
    # indeterminate result is used; rejection of placeholders is irrelevant.
    probe = {name: ([{'rack': 1, 'shelf': 1}] if name == 'pan_positions' else 1) for name in fields}
    check = validate(json.dumps(probe), evidence, baseline)
    if check["status"] in {"INDETERMINATE", "FAILED"}:
        return {**check, "attempts": 0}
    encoded = json.dumps(context, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 8192:
        raise ValueError("recommendation context too large")
    if is_combi:
        fields['pan_positions']['minItems'] = baseline.pan_count
        fields['pan_positions']['maxItems'] = baseline.pan_count
        fields['pan_positions']['items']['properties']['rack']['maximum'] = baseline.rack_count
        if baseline.menu == 'MACKEREL' and baseline.humidity_available is False:
            fields['transition_duration_seconds']['minimum'] = 180
    schema = recommendation_schema(fields) if is_combi else fixed_schema
    messages = [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": encoded}]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        result = validate(await invoke(messages, schema), evidence, baseline)
        if result.get("error_code") != "STRUCTURED_OUTPUT_INVALID":
            return {**result, "attempts": attempt}
    return {**result, "attempts": MAX_ATTEMPTS}
