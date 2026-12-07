"""Validation and SDK options for model-level request parameters."""

import json
from typing import Literal, TypedDict

from pydantic import JsonValue

ServiceTier = Literal["fast", "priority", "ultrafast"]
ExtraRequestParams = dict[str, JsonValue]


class RequestBodyOptions(TypedDict, total=False):
    extra_body: ExtraRequestParams


# SDK extra_body takes precedence over the generated request. Keep the
# transcript, tools, streaming, storage and generation defaults platform-owned.
_RESERVED_PARAMS = frozenset(
    {
        "background",
        "conversation",
        "include",
        "input",
        "instructions",
        "max_completion_tokens",
        "max_output_tokens",
        "max_tokens",
        "messages",
        "model",
        "previous_response_id",
        "prompt",
        "prompt_cache_key",
        "service_tier",
        "store",
        "stream",
        "stream_options",
        "system",
        "temperature",
        "tool_choice",
        "tools",
    }
)


def validate_request_options(
    provider_type: str | None,
    service_tier: str | None,
    extra_request_params: ExtraRequestParams | None,
) -> None:
    if service_tier == "ultrafast" and provider_type != "openai_responses":
        raise ValueError("Ultrafast 仅支持 OpenAI Responses API 供应商")
    if service_tier is not None and provider_type not in {"openai", "openai_responses"}:
        raise ValueError("服务档位仅支持 OpenAI 兼容或 OpenAI Responses API 供应商")
    if extra_request_params:
        reserved = sorted(_RESERVED_PARAMS.intersection(extra_request_params))
        if reserved:
            raise ValueError(f"额外请求参数不能包含平台管理的字段：{', '.join(reserved)}")
        try:
            serialized = json.dumps(extra_request_params, allow_nan=False, ensure_ascii=False)
            serialized.encode("utf-8")
        except ValueError as exc:
            raise ValueError("额外请求参数必须使用有效的 JSON 值") from exc
        # JSONB rejects NUL in keys and values. Paired backslashes are literal.
        if r"\u0000" in serialized.replace(r"\\", ""):
            raise ValueError("额外请求参数不能包含空字符（U+0000）")


def request_body_options(
    provider_type: str,
    service_tier: str | None,
    extra_request_params: ExtraRequestParams | None,
) -> RequestBodyOptions:
    validate_request_options(provider_type, service_tier, extra_request_params)
    body = dict(extra_request_params or {})
    if service_tier is not None:
        body["service_tier"] = service_tier
    return {"extra_body": body} if body else {}
