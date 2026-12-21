"""LLM Provider — unified interface for OpenAI and Anthropic."""

import asyncio
import hashlib
import json
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

import anthropic
import httpx
import openai
import structlog
from langfuse import Langfuse

from agent_platform.browser.context import is_private_browser_run
from agent_platform.core.credentials import decrypt_secret
from agent_platform.core.metering import meter_complete, meter_stream
from agent_platform.llm.request_options import (
    ExtraRequestParams,
    request_body_options,
    validate_request_options,
)
from agent_platform.llm.tool_schema import (
    call_with_schema_fallback,
    prepare_tools,
    stream_with_schema_fallback,
)
from agent_platform.observation.recorder import get_recorder

logger = structlog.get_logger()

# Retry configuration
_MAX_RETRIES = 3
_RETRY_BASE_DELAY = 1.0  # seconds, doubles each attempt: 1s → 2s → 4s


def _is_retryable_error(e: Exception) -> bool:
    """Check if an error is transient and worth retrying."""
    # OpenAI transient errors
    if isinstance(e, (
        openai.APIConnectionError,
        openai.APITimeoutError,
        openai.RateLimitError,
        openai.InternalServerError,
    )):
        return True
    # Anthropic transient errors
    if isinstance(e, (
        anthropic.APIConnectionError,
        anthropic.APITimeoutError,
        anthropic.RateLimitError,
        anthropic.InternalServerError,
    )):
        return True
    # httpx-level transient errors
    if isinstance(e, (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadTimeout)):
        return True
    return False


async def _retry_with_backoff(
    fn_name: str,
    model: str,
    attempt_fn,  # async callable returning T
):
    """Execute attempt_fn with exponential backoff on transient failures."""
    last_error = None
    for attempt in range(1, _MAX_RETRIES + 2):  # 1, 2, 3, 4 (last is non-retry)
        try:
            return await attempt_fn()
        except Exception as e:
            last_error = e
            if attempt <= _MAX_RETRIES and _is_retryable_error(e):
                delay = _RETRY_BASE_DELAY * (2 ** (attempt - 1))
                logger.warning(
                    "LLM API call failed, retrying",
                    fn=fn_name,
                    model=model,
                    attempt=attempt,
                    max_retries=_MAX_RETRIES,
                    delay=delay,
                    error=type(e).__name__ if is_private_browser_run() else str(e),
                )
                await asyncio.sleep(delay)
            else:
                break
    raise last_error


def _classify_llm_error(e: Exception) -> str:
    """Map an exception to a normalized error_type for observability."""
    if isinstance(e, (httpx.RemoteProtocolError, httpx.ConnectError, httpx.ReadTimeout)):
        return "connection"
    if isinstance(e, (httpx.TimeoutException, openai.APITimeoutError, anthropic.APITimeoutError)):
        return "timeout"
    if isinstance(e, (openai.RateLimitError, anthropic.RateLimitError)):
        return "rate_limit"
    if isinstance(e, (openai.APIConnectionError, anthropic.APIConnectionError)):
        return "connection"
    if isinstance(e, openai.InternalServerError):
        return "server_error"
    if isinstance(e, openai.BadRequestError):
        return "invalid_request"
    if isinstance(e, anthropic.BadRequestError):
        return "invalid_request"
    if isinstance(e, anthropic.APIError):
        return "server_error"
    return "unknown"


# ---- Exceptions ----


class LLMStreamError(Exception):
    """Raised when the LLM streaming connection is lost mid-stream."""

    pass


class LLMIncompleteResponseError(RuntimeError):
    """The provider ended the response before it was complete."""

    def __init__(self, reason: str):
        self.reason = reason
        message = {
            "length": "模型达到输出长度限制，任务未完成。",
            "content_filter": "模型响应因内容过滤而结束，任务未完成。",
        }.get(reason, "模型提前结束响应，任务未完成。")
        super().__init__(message)


# ---- Data Types ----


@dataclass
class ToolCall:
    """A single tool call from the model."""

    id: str
    name: str
    arguments: dict


@dataclass
class ToolResult:
    """Result from a tool execution."""

    tool_call_id: str
    output: str
    is_error: bool = False


@dataclass
class LLMChunk:
    """Streaming chunk from the model."""

    type: Literal[
        "text_delta",
        "reasoning_delta",
        "tool_call_start",
        "tool_call_delta",
        "tool_call_end",
        "done",
    ]
    content: str | None = None
    tool_call: ToolCall | None = None
    argument_delta: str | None = None  # Raw argument string delta for tool_call_delta
    usage: dict | None = None
    stop_reason: str | None = None
    tool_call_index: int | None = None
    response_items: list[dict] | None = field(default=None, repr=False)


@dataclass
class LLMResponse:
    """Complete (non-streaming) response from the model."""

    content: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None
    usage: dict | None = None


@dataclass
class LLMMessage:
    """Unified message format for both providers."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[dict] | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    name: str | None = None
    # Per-request runtime context (clock, taint notices). Never part of the
    # cached system prefix.
    transient: bool = False
    omit_from_trace: bool = False
    response_items: list[dict] | None = field(default=None, repr=False)


# ---- Provider Interface ----


class LLMProvider(ABC):
    """Abstract LLM provider."""

    billing_tenant_id: UUID | None = None
    billing_user_id: UUID | None = None

    @abstractmethod
    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Non-streaming completion."""

    @abstractmethod
    def stream(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncGenerator[LLMChunk]:
        """Streaming completion."""

    def _convert_tools(self, tools: list[dict]) -> list[dict]:
        """Override per-provider to convert OpenAI tool format."""
        return tools


# ---- OpenAI Provider ----


class OpenAIProvider(LLMProvider):
    """
    Supports: OpenAI, DeepSeek, OpenRouter, Ollama, vLLM, LocalAI
    All services compatible with OpenAI Chat Completions API.
    """

    provider_type = "openai"

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str,
        default_temperature: float | None = None,
        default_max_tokens: int | None = None,
        enable_retry: bool = True,
        langfuse_client: Langfuse | None = None,
        supports_vision: bool = False,
        service_tier: str | None = None,
        extra_request_params: ExtraRequestParams | None = None,
    ):
        self._request_body_options = request_body_options(self.provider_type, service_tier, extra_request_params)
        self.client = openai.AsyncOpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=httpx.Timeout(120.0, connect=10.0),
        )
        self.model = model
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self.enable_retry = enable_retry
        self.langfuse_client = langfuse_client
        self.supports_vision = supports_vision

    def _prompt_cache_kwargs(self, messages: list[LLMMessage], tools: list[dict] | None) -> dict:
        """Official OpenAI routing hint; compatible endpoints reject unknown params."""
        base = str(getattr(self.client, "base_url", "") or "")
        if "api.openai.com" not in base or not self.model.startswith("gpt-5"):
            return {}
        system_text = "\n".join(
            str(m.content) for m in messages if m.role == "system" and not m.transient
        )
        tool_names = ",".join(sorted(
            tool.get("function", {}).get("name", "") for tool in (tools or [])
        ))
        digest = hashlib.sha256(
            f"{self.model}|{system_text}|{tool_names}".encode()
        ).hexdigest()
        return {"prompt_cache_key": digest[:32]}

    @meter_complete
    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        openai_messages = self._to_openai_messages(messages)
        tools = prepare_tools(tools, provider=self.provider_type, model=self.model)
        temp = temperature if temperature is not None else self.default_temperature
        mt = max_tokens if max_tokens is not None else self.default_max_tokens
        t_start = time.monotonic()
        retries = 0
        cache_kwargs = self._prompt_cache_kwargs(messages, tools)

        async def _call():
            nonlocal retries
            try:
                return await call_with_schema_fallback(
                    lambda current_tools: self.client.chat.completions.create(
                        model=self.model,
                        messages=openai_messages,
                        tools=current_tools,
                        stream=False,
                        **self._request_body_options,
                        **cache_kwargs,
                        **({"max_tokens": mt} if mt is not None else {}),
                        **({"temperature": temp} if temp is not None else {}),
                    ),
                    tools, provider=self.provider_type, model=self.model,
                )
            except Exception:
                retries += 1
                raise

        try:
            if self.enable_retry:
                resp = await _retry_with_backoff("OpenAI.complete", self.model, _call)
            else:
                resp = await _call()
        except Exception as e:
            get_recorder().record_llm_call(
                model=self.model,
                provider="openai",
                duration_ms=int((time.monotonic() - t_start) * 1000),
                retry_count=max(retries - 1, 0),
                final_status="failed",
                error_type=_classify_llm_error(e),
                temperature=temp,
                max_tokens=mt,
                tools_count=len(tools) if tools else 0,
            )
            raise

        parsed = self._parse_response(resp)
        usage = parsed.usage or {}
        cache_read = 0
        cache_creation = 0
        details = getattr(resp.usage, "prompt_tokens_details", None)
        if details:
            cache_read = getattr(details, "cached_tokens", 0) or 0
            cache_creation = getattr(details, "cache_creation", 0) or 0
        duration_ms = int((time.monotonic() - t_start) * 1000)
        completion = usage.get("completion_tokens", 0)
        get_recorder().record_llm_call(
            model=self.model,
            provider="openai",
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=completion,
            total_tokens=usage.get("total_tokens", 0),
            cache_read_tokens=cache_read,
            cache_creation_tokens=cache_creation,
            duration_ms=duration_ms,
            output_tokens_per_sec=(completion / max(duration_ms / 1000, 0.001)) if completion else None,
            retry_count=retries,
            final_status="success",
            stop_reason=parsed.stop_reason,
            temperature=temp,
            max_tokens=mt,
            tools_count=len(tools) if tools else 0,
        )
        return parsed

    @meter_stream
    async def stream(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncGenerator[LLMChunk]:
        openai_messages = self._to_openai_messages(messages)
        tools = prepare_tools(tools, provider=self.provider_type, model=self.model)
        temp = temperature if temperature is not None else self.default_temperature
        mt = max_tokens or self.default_max_tokens

        # Observation stats for this call
        t_start = time.monotonic()
        first_chunk_at: float | None = None
        cache_read_tokens = 0
        cache_creation_tokens = 0
        retries = 0
        llm_error_type: str | None = None
        stop_reason: str | None = None

        # Start Langfuse generation if available
        gen_obs = None
        if self.langfuse_client and not is_private_browser_run():
            from agent_platform.observation import get_current_observation
            parent = get_current_observation()
            trace_messages = openai_messages
            if any(message.omit_from_trace for message in messages):
                trace_messages = self._to_openai_messages([m for m in messages if not m.omit_from_trace])
            factory = parent.start_observation if parent else self.langfuse_client.start_observation
            gen_obs = factory(
                name="OpenAI Chat Completion",
                as_type="generation",
                model=self.model,
                model_parameters={
                    "temperature": temp,
                    "max_tokens": str(mt) if mt else None,
                },
                input=sanitize_messages_for_trace(trace_messages),
            )

        accumulated_text = ""
        accumulated_tool_calls: list[dict] = []
        last_usage = None

        try:
            cache_kwargs = self._prompt_cache_kwargs(messages, tools)

            async def _open_stream():
                nonlocal retries
                try:
                    return await call_with_schema_fallback(
                        lambda current_tools: self.client.chat.completions.create(
                            model=self.model,
                            messages=openai_messages,
                            tools=current_tools,
                            stream=True,
                            stream_options={"include_usage": True},
                            **self._request_body_options,
                            **cache_kwargs,
                            **({"max_tokens": mt} if mt is not None else {}),
                            **({"temperature": temp} if temp is not None else {}),
                        ),
                        tools, provider=self.provider_type, model=self.model,
                    )
                except Exception:
                    retries += 1
                    raise

            try:
                if self.enable_retry:
                    stream = await _retry_with_backoff("OpenAI.stream", self.model, _open_stream)
                else:
                    stream = await _open_stream()
            except Exception as e:
                llm_error_type = "timeout" if isinstance(e, openai.APITimeoutError) else "server_error"
                logger.warning("LLM stream connection failed after retries (OpenAI)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
                if gen_obs:
                    gen_obs.update(level="ERROR", status_message=str(e))
                    gen_obs.end()
                raise LLMStreamError(f"LLM 流式连接失败: {e}") from e

            try:
                async for event in stream:
                    if event.usage:
                        details = getattr(event.usage, "prompt_tokens_details", None)
                        if details:
                            cache_read_tokens = getattr(details, "cached_tokens", 0) or 0
                            cache_creation_tokens = getattr(details, "cache_creation", 0) or 0
                    for chunk in self._parse_stream_events(event):
                        if first_chunk_at is None and chunk.type in ("text_delta", "tool_call_start"):
                            first_chunk_at = time.monotonic()
                        if chunk.type == "text_delta" and chunk.content:
                            accumulated_text += chunk.content
                        elif chunk.type in ("tool_call_start", "tool_call_delta"):
                            pass  # tool calls tracked below
                        elif chunk.type == "done":
                            last_usage = chunk.usage
                            if chunk.stop_reason:
                                stop_reason = chunk.stop_reason
                        yield chunk
            except httpx.RemoteProtocolError as e:
                llm_error_type = "connection"
                logger.warning("LLM stream connection lost (OpenAI)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
                if gen_obs:
                    gen_obs.update(level="ERROR", status_message=str(e))
                    gen_obs.end()
                raise LLMStreamError(f"LLM 流式连接中断: {e}") from e
            except openai.APITimeoutError as e:
                llm_error_type = "timeout"
                logger.warning("LLM API timeout (OpenAI)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
                if gen_obs:
                    gen_obs.update(level="ERROR", status_message=str(e))
                    gen_obs.end()
                raise LLMStreamError(f"LLM API 超时: {e}") from e
            except openai.APIConnectionError as e:
                llm_error_type = "connection"
                logger.warning("LLM API connection error (OpenAI)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
                if gen_obs:
                    gen_obs.update(level="ERROR", status_message=str(e))
                    gen_obs.end()
                raise LLMStreamError(f"LLM API 连接失败: {e}") from e
        except (asyncio.CancelledError, GeneratorExit):
            llm_error_type = "interrupted"
            raise
        except Exception:
            llm_error_type = llm_error_type or "server_error"
            raise
        finally:
            if gen_obs:
                output = accumulated_text
                if accumulated_tool_calls:
                    output = json.dumps(
                        {"text": accumulated_text, "tool_calls": accumulated_tool_calls},
                        ensure_ascii=False,
                    )
                usage_details = None
                if last_usage:
                    usage_details = {
                        "input": last_usage.get("prompt_tokens", 0),
                        "output": last_usage.get("completion_tokens", 0),
                        "total": last_usage.get("total_tokens", 0),
                    }
                gen_obs.update(
                    output=output,
                    usage_details=usage_details,
                )
                gen_obs.end()

            # Record into observability detail table (fire-and-forget)
            prompt = (last_usage or {}).get("prompt_tokens", 0)
            completion = (last_usage or {}).get("completion_tokens", 0)
            total = (last_usage or {}).get("total_tokens", 0)
            duration_ms = int((time.monotonic() - t_start) * 1000)
            ttft_ms = int((first_chunk_at - t_start) * 1000) if first_chunk_at else None
            get_recorder().record_llm_call(
                model=self.model,
                provider="openai",
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                ttft_ms=ttft_ms,
                duration_ms=duration_ms,
                output_tokens_per_sec=(completion / max(duration_ms / 1000, 0.001)) if completion else None,
                retry_count=max(retries - 1, 0) if llm_error_type else retries,
                final_status="failed" if llm_error_type else "success",
                error_type=llm_error_type,
                stop_reason=stop_reason,
                temperature=temp,
                max_tokens=mt,
                tools_count=len(tools) if tools else 0,
            )

    def _to_openai_messages(self, messages: list[LLMMessage]) -> list[dict]:
        result = []
        for msg in messages:
            if msg.role == "tool":
                result.append(
                    {
                        "role": "tool",
                        "content": msg.content,
                        "tool_call_id": msg.tool_call_id,
                    }
                )
            elif msg.role == "assistant" and msg.tool_calls:
                result.append(
                    {
                        "role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {
                                    "name": tc.name,
                                    "arguments": __import__("json").dumps(tc.arguments),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            else:
                result.append({"role": msg.role, "content": msg.content})
        return result

    def _parse_response(self, resp) -> LLMResponse:
        msg = resp.choices[0].message
        tool_calls = []
        if msg.tool_calls:
            for tc in msg.tool_calls:
                args = tc.function.arguments
                if isinstance(args, str):
                    import json

                    args = json.loads(args)
                tool_calls.append(
                    ToolCall(
                        id=tc.id,
                        name=tc.function.name,
                        arguments=args,
                    )
                )
        usage = None
        if resp.usage:
            usage = {
                "prompt_tokens": resp.usage.prompt_tokens,
                "completion_tokens": resp.usage.completion_tokens,
                "total_tokens": resp.usage.total_tokens,
            }
        return LLMResponse(
            content=msg.content or "",
            tool_calls=tool_calls,
            stop_reason=resp.choices[0].finish_reason,
            usage=usage,
        )

    def _parse_stream_events(self, event) -> list[LLMChunk]:
        """Preserve every delta, including parallel calls in the same SSE event."""
        usage = None
        if event.usage:
            usage = {
                "prompt_tokens": event.usage.prompt_tokens,
                "completion_tokens": event.usage.completion_tokens,
                "total_tokens": event.usage.total_tokens,
            }
        if not event.choices:
            return [LLMChunk(type="done", usage=usage)] if usage else []

        choice = event.choices[0]
        delta = choice.delta
        chunks: list[LLMChunk] = []
        if delta:
            reasoning_content = getattr(delta, "reasoning_content", None)
            if reasoning_content:
                chunks.append(LLMChunk(type="reasoning_delta", content=reasoning_content))
            if delta.content:
                chunks.append(LLMChunk(type="text_delta", content=delta.content))
            for tc in getattr(delta, "tool_calls", None) or []:
                function = tc.function
                if function is None:
                    continue
                name = function.name or ""
                arguments = function.arguments
                if name or arguments:
                    chunks.append(LLMChunk(
                        type="tool_call_start" if name else "tool_call_delta",
                        tool_call=ToolCall(id=tc.id or "", name=name, arguments={}),
                        argument_delta=arguments or None,
                        tool_call_index=getattr(tc, "index", None),
                    ))
        if choice.finish_reason or usage:
            chunks.append(LLMChunk(type="done", stop_reason=choice.finish_reason, usage=usage))
        return chunks


# ---- Anthropic Provider ----


def _with_cache_control(message: dict) -> dict:
    """Return a copy of an Anthropic message with a breakpoint on its last block."""
    content = message.get("content")
    if isinstance(content, str):
        if not content:
            return message
        return {
            **message,
            "content": [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}],
        }
    if isinstance(content, list) and content:
        blocks = list(content)
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        return {**message, "content": blocks}
    return message


class AnthropicProvider(LLMProvider):
    """
    Supports: Anthropic Claude series models.
    Uses Anthropic Messages API with native format.
    """

    SYSTEM_PROMPT_PLACEHOLDER = "__SYSTEM__"

    provider_type = "anthropic"

    def __init__(
        self,
        model: str,
        api_key: str,
        default_temperature: float | None = None,
        default_max_tokens: int = 4096,
        enable_retry: bool = True,
        langfuse_client: Langfuse | None = None,
        supports_vision: bool = False,
        extra_request_params: ExtraRequestParams | None = None,
    ):
        self._request_body_options = request_body_options(self.provider_type, None, extra_request_params)
        self.client = anthropic.AsyncAnthropic(
            api_key=api_key,
            timeout=120.0,
        )
        self.model = model
        self.default_temperature = default_temperature
        self.default_max_tokens = default_max_tokens
        self.enable_retry = enable_retry
        self.langfuse_client = langfuse_client
        self.supports_vision = supports_vision

    @meter_complete
    async def complete(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        system_content, anthropic_messages = self._to_anthropic_format(messages)
        tools = prepare_tools(tools, provider=self.provider_type, model=self.model)
        temp = temperature if temperature is not None else self.default_temperature
        mt = max_tokens if max_tokens is not None else self.default_max_tokens
        t_start = time.monotonic()
        retries = 0

        async def _call():
            nonlocal retries
            try:
                return await call_with_schema_fallback(
                    lambda current_tools: self.client.messages.create(
                        model=self.model,
                        system=system_content,
                        messages=anthropic_messages,
                        tools=self._convert_tools(current_tools) if current_tools else None,
                        max_tokens=mt,
                        **self._request_body_options,
                        **({"temperature": temp} if temp is not None else {}),
                    ),
                    tools, provider=self.provider_type, model=self.model,
                )
            except Exception:
                retries += 1
                raise

        try:
            if self.enable_retry:
                resp = await _retry_with_backoff("Anthropic.complete", self.model, _call)
            else:
                resp = await _call()
        except Exception as e:
            get_recorder().record_llm_call(
                model=self.model,
                provider="anthropic",
                duration_ms=int((time.monotonic() - t_start) * 1000),
                retry_count=max(retries - 1, 0),
                final_status="failed",
                error_type=_classify_llm_error(e),
                temperature=temp,
                max_tokens=mt,
                tools_count=len(tools) if tools else 0,
            )
            raise

        parsed = self._parse_response(resp)
        usage = parsed.usage or {}
        duration_ms = int((time.monotonic() - t_start) * 1000)
        completion = usage.get("completion_tokens", 0)
        get_recorder().record_llm_call(
            model=self.model,
            provider="anthropic",
            prompt_tokens=usage.get("prompt_tokens", 0),
            completion_tokens=completion,
            total_tokens=usage.get("total_tokens", 0),
            cache_read_tokens=getattr(resp.usage, "cache_read_input_tokens", 0) or 0,
            cache_creation_tokens=getattr(resp.usage, "cache_creation_input_tokens", 0) or 0,
            duration_ms=duration_ms,
            output_tokens_per_sec=(completion / max(duration_ms / 1000, 0.001)) if completion else None,
            retry_count=retries,
            final_status="success",
            stop_reason=parsed.stop_reason,
            temperature=temp,
            max_tokens=mt,
            tools_count=len(tools) if tools else 0,
        )
        return parsed

    @meter_stream
    async def stream(
        self,
        messages: list[LLMMessage],
        tools: list[dict] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> AsyncGenerator[LLMChunk]:
        system_content, anthropic_messages = self._to_anthropic_format(messages)
        tools = prepare_tools(tools, provider=self.provider_type, model=self.model)
        temp = temperature if temperature is not None else self.default_temperature
        mt = max_tokens or self.default_max_tokens

        # Observation stats for this call
        t_start = time.monotonic()
        first_chunk_at: float | None = None
        cache_read_tokens = 0
        cache_creation_tokens = 0
        retries = 0
        llm_error_type: str | None = None
        stop_reason: str | None = None

        # Start Langfuse generation if available
        gen_obs = None
        if self.langfuse_client and not is_private_browser_run():
            from agent_platform.observation import get_current_observation
            trace_system, trace_messages = system_content, anthropic_messages
            if any(message.omit_from_trace for message in messages):
                trace_system, trace_messages = self._to_anthropic_format([m for m in messages if not m.omit_from_trace])
            model_input = {"system": trace_system, "messages": trace_messages}
            parent = get_current_observation()
            factory = parent.start_observation if parent else self.langfuse_client.start_observation
            gen_obs = factory(
                name="Anthropic Messages",
                as_type="generation",
                model=self.model,
                model_parameters={
                    "temperature": temp,
                    "max_tokens": mt,
                },
                input=sanitize_messages_for_trace(model_input),
            )

        accumulated_text = ""
        accumulated_tool_calls: list[dict] = []
        last_usage = None
        input_tokens = 0

        async def _open_stream():
            nonlocal retries
            try:
                return stream_with_schema_fallback(
                    lambda current_tools: self.client.messages.stream(
                        model=self.model,
                        system=system_content,
                        messages=anthropic_messages,
                        tools=self._convert_tools(current_tools) if current_tools else None,
                        max_tokens=mt,
                        **self._request_body_options,
                        **({"temperature": temp} if temp is not None else {}),
                    ),
                    tools, provider=self.provider_type, model=self.model,
                )
            except Exception:
                retries += 1
                raise

        try:
            if self.enable_retry:
                stream_ctx = await _retry_with_backoff("Anthropic.stream", self.model, _open_stream)
            else:
                stream_ctx = await _open_stream()
        except Exception as e:
            llm_error_type = "server_error"
            logger.warning("LLM stream connection failed after retries (Anthropic)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
            if gen_obs:
                gen_obs.update(level="ERROR", status_message=str(e))
                gen_obs.end()
            raise LLMStreamError(f"LLM 流式连接失败: {e}") from e

        try:
            async with stream_ctx as stream:
                async for event in stream:
                    # message_start carries the input token count; merge it into
                    # the done chunk's usage (message_delta only reports output).
                    if event.type == "message_start":
                        start_usage = getattr(event.message, "usage", None)
                        if start_usage:
                            input_tokens = getattr(start_usage, "input_tokens", 0) or 0
                            cache_read_tokens = getattr(start_usage, "cache_read_input_tokens", 0) or 0
                            cache_creation_tokens = getattr(start_usage, "cache_creation_input_tokens", 0) or 0
                        continue
                    chunk = self._parse_stream_event(event)
                    if chunk and first_chunk_at is None and chunk.type in ("text_delta", "tool_call_start"):
                        first_chunk_at = time.monotonic()
                    if chunk:
                        if chunk.type == "text_delta" and chunk.content:
                            accumulated_text += chunk.content
                        elif chunk.type == "done":
                            if chunk.usage is not None and input_tokens:
                                chunk.usage["prompt_tokens"] = input_tokens
                                chunk.usage["total_tokens"] = (
                                    input_tokens + chunk.usage.get("completion_tokens", 0)
                                )
                            last_usage = chunk.usage
                            if chunk.stop_reason:
                                stop_reason = chunk.stop_reason
                        yield chunk
        except httpx.RemoteProtocolError as e:
            llm_error_type = "connection"
            logger.warning("LLM stream connection lost (Anthropic)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
            if gen_obs:
                gen_obs.update(level="ERROR", status_message=str(e))
                gen_obs.end()
            raise LLMStreamError(f"LLM 流式连接中断: {e}") from e
        except anthropic.APITimeoutError as e:
            llm_error_type = "timeout"
            logger.warning("LLM API timeout (Anthropic)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
            if gen_obs:
                gen_obs.update(level="ERROR", status_message=str(e))
                gen_obs.end()
            raise LLMStreamError(f"LLM API 超时: {e}") from e
        except anthropic.APIConnectionError as e:
            llm_error_type = "connection"
            logger.warning("LLM API connection error (Anthropic)", model=self.model, error=type(e).__name__ if is_private_browser_run() else str(e))
            if gen_obs:
                gen_obs.update(level="ERROR", status_message=str(e))
                gen_obs.end()
            raise LLMStreamError(f"LLM API 连接失败: {e}") from e
        except (asyncio.CancelledError, GeneratorExit):
            llm_error_type = "interrupted"
            raise
        except Exception:
            llm_error_type = "server_error"
            raise
        finally:
            if gen_obs:
                output = accumulated_text
                if accumulated_tool_calls:
                    output = json.dumps(
                        {"text": accumulated_text, "tool_calls": accumulated_tool_calls},
                        ensure_ascii=False,
                    )
                usage_details = None
                if last_usage:
                    usage_details = {
                        "input": last_usage.get("prompt_tokens", 0),
                        "output": last_usage.get("completion_tokens", 0),
                        "total": last_usage.get("total_tokens", 0),
                    }
                gen_obs.update(
                    output=output,
                    usage_details=usage_details,
                )
                gen_obs.end()

            # Record into observability detail table (fire-and-forget)
            prompt = (last_usage or {}).get("prompt_tokens", 0)
            completion = (last_usage or {}).get("completion_tokens", 0)
            total = (last_usage or {}).get("total_tokens", 0)
            duration_ms = int((time.monotonic() - t_start) * 1000)
            ttft_ms = int((first_chunk_at - t_start) * 1000) if first_chunk_at else None
            get_recorder().record_llm_call(
                model=self.model,
                provider="anthropic",
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=total,
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                ttft_ms=ttft_ms,
                duration_ms=duration_ms,
                output_tokens_per_sec=(completion / max(duration_ms / 1000, 0.001)) if completion else None,
                retry_count=max(retries - 1, 0) if llm_error_type else retries,
                final_status="failed" if llm_error_type else "success",
                error_type=llm_error_type,
                stop_reason=stop_reason,
                temperature=temp,
                max_tokens=mt,
                tools_count=len(tools) if tools else 0,
            )

    def _to_anthropic_format(self, messages: list[LLMMessage]) -> tuple[list[dict] | None, list[dict]]:
        """Split messages into cacheable system blocks + message array."""
        system_parts: list[str] = []
        transient_parts: list[str] = []
        result: list[dict] = []
        # Last message that may carry a breakpoint. Transient runtime context
        # (the clock) changes every request, so it can only sit after it.
        last_cacheable: int | None = None

        for msg in messages:
            if msg.role == "system":
                target = transient_parts if msg.transient else system_parts
                # Keep SystemPrompt intact: it carries the cacheable prefix length.
                target.append(msg.content if isinstance(msg.content, str) else str(msg.content))
            elif msg.role == "assistant" and msg.tool_calls:
                blocks = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls:
                    blocks.append(
                        {
                            "type": "tool_use",
                            "id": tc.id,
                            "name": tc.name,
                            "input": tc.arguments,
                        }
                    )
                result.append({"role": "assistant", "content": blocks})
            elif msg.role == "tool":
                result.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": msg.tool_call_id,
                                "content": msg.content or "",
                            }
                        ],
                    }
                )
            else:
                result.append({"role": msg.role, "content": msg.content})
            if msg.role != "system" and not msg.transient:
                last_cacheable = len(result) - 1

        system_blocks: list[dict] = []
        if system_parts:
            # The instruction prefix is the cache breakpoint; per-request context
            # (memories, portrait, workspace files) follows it uncached so it
            # cannot evict the prefix on every turn.
            combined = "\n\n".join(str(part) for part in system_parts)
            stable_end = getattr(system_parts[0], "stable_length", 0)
            if 0 < stable_end < len(combined):
                stable_text = combined[:stable_end]
                volatile_text = combined[stable_end:].lstrip("\n")
            else:
                stable_text, volatile_text = combined, ""
            system_blocks.append({
                "type": "text",
                "text": stable_text,
                "cache_control": {"type": "ephemeral"},
            })
            if volatile_text:
                system_blocks.append({"type": "text", "text": volatile_text})
        if transient_parts:
            system_blocks.append({"type": "text", "text": "\n\n".join(transient_parts)})

        # Rolling breakpoint: the next ReAct iteration re-reads everything up to
        # this message instead of reprocessing the whole conversation.
        if last_cacheable is not None and result:
            result[last_cacheable] = _with_cache_control(result[last_cacheable])
        return (system_blocks or None), result

    def _convert_tools(self, tools: list[dict]) -> list[dict]:
        """Convert OpenAI function format to Anthropic tool format."""
        converted = [
            {
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"]["parameters"],
            }
            for t in tools
        ]
        if converted:
            # One breakpoint covers the whole tool block.
            converted[-1] = {**converted[-1], "cache_control": {"type": "ephemeral"}}
        return converted

    def _parse_response(self, resp) -> LLMResponse:
        content = ""
        tool_calls = []
        for block in resp.content:
            if block.type == "text":
                content += block.text
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=block.id,
                        name=block.name,
                        arguments=block.input,
                    )
                )
        usage = {
            "prompt_tokens": resp.usage.input_tokens,
            "completion_tokens": resp.usage.output_tokens,
            "total_tokens": resp.usage.input_tokens + resp.usage.output_tokens,
        }
        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            stop_reason=resp.stop_reason,
            usage=usage,
        )

    def _parse_stream_event(self, event) -> LLMChunk | None:
        if event.type == "content_block_start":
            block = event.content_block
            if block.type == "tool_use":
                return LLMChunk(
                    type="tool_call_start",
                    tool_call_index=getattr(event, "index", None),
                    tool_call=ToolCall(
                        id=block.id or "",
                        name=block.name,
                        arguments={},
                    ),
                )
            elif block.type == "text":
                return LLMChunk(type="text_delta", content="")
        elif event.type == "content_block_delta":
            delta = event.delta
            if delta.type == "text_delta":
                return LLMChunk(type="text_delta", content=delta.text)
            elif delta.type == "thinking_delta":
                return LLMChunk(type="reasoning_delta", content=delta.thinking)
            elif delta.type == "input_json_delta":
                return LLMChunk(
                    type="tool_call_delta",
                    argument_delta=delta.partial_json,
                    tool_call_index=getattr(event, "index", None),
                )
            elif delta.type == "tool_use_delta":
                return LLMChunk(
                    type="tool_call_delta",
                    argument_delta=json.dumps(delta.input) if delta.input is not None else None,
                    tool_call_index=getattr(event, "index", None),
                    tool_call=ToolCall(
                        id=delta.id or "",
                        name="",
                        arguments=delta.input or {},
                    ),
                )
        elif event.type == "message_delta":
            usage = None
            if event.usage:
                usage = {
                    "prompt_tokens": getattr(event.usage, "input_tokens", 0),
                    "completion_tokens": getattr(event.usage, "output_tokens", 0),
                    "total_tokens": 0,
                }
            return LLMChunk(
                type="done",
                stop_reason=event.delta.stop_reason,
                usage=usage,
            )
        return None


# ---- Multimodal Helpers ----

VISION_CAPABLE_PATTERNS: tuple[str, ...] = (
    "gpt-4o",
    "gpt-4-vision",
    "gpt-5",
    "claude-3",
    "claude-4",
    "qwen-vl",
    "qwen2-vl",
    "gemini",
    "sonnet",
    "opus",
    "haiku",
    "glm-4v",
)
NON_VISION_PATTERNS: tuple[str, ...] = (
    "deepseek-coder",
    "gpt-3.5-turbo",
    "text-embedding",
    "text-ada",
)


def supports_vision(provider_type: str, model_name: str) -> bool:
    """Best-effort check whether the model can accept image content."""
    name = (model_name or "").lower()
    if any(p in name for p in NON_VISION_PATTERNS):
        return False
    if provider_type == "anthropic":
        return True
    if "vl" in name:
        return True
    return any(p in name for p in VISION_CAPABLE_PATTERNS)


def build_image_url_refs(attachments: list[dict] | None) -> str:
    """Build markdown image reference links from attachment metadata.

    Used for non-multimodal models so they can see image URLs and invoke
    OCR tools to process images.
    """
    if not attachments:
        return ""
    refs: list[str] = []
    for a in attachments:
        label = a.get("filename") or "image"
        refs.append(f"[图片: {label}]({a['url']})")
    return "\n".join(refs)


def build_user_content(
    text: str,
    attachments: list[dict] | None,
    provider_type: str,
    to_data_uri: "callable[[str, str], str]",
) -> str | list[dict]:
    """Compile a user message's content payload, with optional images.

    - No attachments → returns the original ``text`` (string) for backward
      compatibility with every existing call site.
    - With attachments → always converts images to base64 data URIs for
      sending to the LLM (avoids URL accessibility issues with external
      providers).  Image URL references are appended to the text portion
      so both the model and the user can see where each image lives.

    Args:
        text: The user's text portion. May be empty.
        attachments: List of {key, url, mime, size, filename} dicts.
        provider_type: ``"openai"`` (or openai-compatible) or ``"anthropic"``.
        to_data_uri: Required ``callable(key, mime) -> "data:..."`` that
            downloads image bytes and returns a base64 data URI.  Used for
            both new messages and history re-hydration.
    """
    if not attachments:
        return text

    is_anthropic = provider_type == "anthropic"

    # Always resolve images to base64 data URIs for the multimodal blocks,
    # and collect URL references to embed in the text portion.
    resolved: list[tuple[dict, str]] = []  # (attachment, data_uri)
    url_refs: list[str] = []
    for a in attachments:
        uri = to_data_uri(a["key"], a["mime"])
        resolved.append((a, uri))
        label = a.get("filename") or "image"
        url_refs.append(f"[图片: {label}]({a['url']})")

    # Build the text block: original text + image URL references
    final_text = text
    if url_refs:
        refs_block = "\n".join(url_refs)
        final_text = f"{text}\n\n{refs_block}" if text else refs_block

    blocks: list[dict] = []
    if final_text:
        blocks.append({"type": "text", "text": final_text})

    for _attachment, uri in resolved:
        if is_anthropic:
            # Anthropic base64 source: data:<mime>;base64,<payload>
            payload = uri.split(",", 1)[1] if "," in uri else uri
            blocks.append(
                {
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": uri[5:].split(";", 1)[0],
                        "data": payload,
                    },
                }
            )
        else:
            # OpenAI / openai-compatible — use base64 data URI directly
            blocks.append({"type": "image_url", "image_url": {"url": uri}})

    return blocks


def build_image_message_content(
    text: str,
    data_uri: str,
    provider_type: str,
) -> list[dict]:
    """Build a user-role content payload embedding one screenshot data URI.

    Used by the ui_screenshot flow (docs/22-浏览器页面自动化 M4): the frontend
    captures a SoM-annotated viewport screenshot; the backend injects it as an
    ephemeral user-role image message (never persisted, never sent to Langfuse).

    Args:
        text: Short caption explaining the image (mark/ref correspondence).
        data_uri: ``"data:image/webp;base64,..."``.
        provider_type: ``"anthropic"`` or openai-compatible.
    """
    blocks: list[dict] = []
    if text:
        blocks.append({"type": "text", "text": text})
    if provider_type == "anthropic":
        # "data:<mime>;base64,<payload>" → base64 source block
        body = data_uri[5:] if data_uri.startswith("data:") else data_uri
        media_type, _, payload = body.partition(";base64,")
        blocks.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type or "image/png",
                    "data": payload or body,
                },
            }
        )
    else:
        blocks.append({"type": "image_url", "image_url": {"url": data_uri}})
    return blocks


def sanitize_messages_for_trace(payload):
    """Deep-copy an LLM wire payload with base64 image bodies stripped.

    Langfuse generation ``input=`` logging must never receive megabytes of
    base64 screenshot data (trace hygiene + storage cost). Image blocks are
    replaced with a short placeholder; everything else passes through.

    Accepts either an OpenAI-style ``list[dict]`` of messages or the Anthropic
    ``{"system": ..., "messages": [...]}`` dict.
    """

    def _sanitize_block(block):
        if not isinstance(block, dict):
            return block
        btype = block.get("type")
        if btype == "image_url":
            return {"type": "image_url", "image_url": {"url": "[image omitted]"}}
        if btype == "image":
            src = block.get("source")
            if isinstance(src, dict):
                src = {**src, "data": "[image omitted]"}
            return {**block, "source": src}
        return block

    def _sanitize_content(content):
        if isinstance(content, list):
            return [_sanitize_block(b) for b in content]
        return content

    def _sanitize_messages(messages):
        return [
            (
                {**m, "content": _sanitize_content(m.get("content"))}
                if isinstance(m, dict)
                else m
            )
            for m in messages
        ]

    if isinstance(payload, dict):
        out = dict(payload)
        if isinstance(out.get("messages"), list):
            out["messages"] = _sanitize_messages(out["messages"])
        return out
    if isinstance(payload, list):
        return _sanitize_messages(payload)
    return payload


# ---- Provider Factory ----


def create_provider(
    provider: str,
    model: str,
    base_url: str | None = None,
    api_key: str | None = None,
    temperature: float | None = None,
    enable_retry: bool = True,
    langfuse_client: Langfuse | None = None,
    supports_vision: bool = False,
    service_tier: str | None = None,
    extra_request_params: ExtraRequestParams | None = None,
    tenant_id: UUID | None = None,
    user_id: UUID | None = None,
) -> LLMProvider:
    """Create an LLM provider instance.

    All parameters (provider, model, base_url, api_key) must be supplied
    by the caller — there are no global defaults.

    ``supports_vision`` comes from the model's DB config
    (``llm_models.is_multimodal``), not from name sniffing — it gates
    image-content flows such as ui_screenshot.
    """
    def bind(client: LLMProvider) -> LLMProvider:
        client.billing_tenant_id = tenant_id
        client.billing_user_id = user_id
        return client

    api_key = decrypt_secret(api_key)
    if provider == "anthropic":
        validate_request_options(provider, service_tier, None)
        return bind(AnthropicProvider(
            model=model,
            api_key=api_key or "",
            default_temperature=temperature,
            enable_retry=enable_retry,
            langfuse_client=langfuse_client,
            supports_vision=supports_vision,
            extra_request_params=extra_request_params,
        ))
    if provider == "openai_responses":
        from agent_platform.llm.responses import OpenAIResponsesProvider

        provider_class = OpenAIResponsesProvider
    else:
        provider_class = OpenAIProvider
    return bind(provider_class(
        model=model,
        base_url=base_url or "",
        api_key=api_key or "",
        default_temperature=temperature,
        enable_retry=enable_retry,
        langfuse_client=langfuse_client,
        supports_vision=supports_vision,
        service_tier=service_tier,
        extra_request_params=extra_request_params,
    ))
