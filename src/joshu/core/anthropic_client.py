"""
Native Anthropic Messages API client.

Talks to `POST /v1/messages` over httpx (no extra dependency) and exposes the
same `complete()` interface as `OpenAIChatClient`, so the agent loop doesn't
know which one it has. The conversation stays in OpenAI format; this module
translates it on the way out and translates the server-sent events back:

- system messages become the top-level `system` blocks;
- assistant `tool_calls` become `tool_use` blocks, and consecutive `tool`
  messages (plus any note that follows them) become one `user` message of
  `tool_result` blocks;
- with `cache_breakpoints`, `cache_control` marks the last system block, the
  last tool and the last block of the last message, so each request of a tool
  loop reuses everything before it from Anthropic's prompt cache;
- extended thinking is on for "think hard" requests (`effort="high"`); its
  signed blocks ride along on the turn (`AssistantTurn.thinking_blocks`) and
  are sent back with the tool results, as the API requires.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx

from joshu.core.llm_client import (
    DEFAULT_REQUEST_RETRIES,
    DEFAULT_REQUEST_TIMEOUT,
    FAILOVER_STATUS,
    AssistantTurn,
    LLMError,
    ToolCall,
    _merged,
)

logger = logging.getLogger(__name__)

ANTHROPIC_VERSION = "2023-06-01"
EPHEMERAL = {"type": "ephemeral"}

# 529 is Anthropic's "overloaded"
UNAVAILABLE_STATUS = FAILOVER_STATUS | {529}
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
MAX_BACKOFF = 8.0
MAX_RETRY_AFTER = 30.0

# Extended thinking needs a budget of at least 1,024 tokens below max_tokens
MIN_THINKING_BUDGET = 1024
MAX_THINKING_BUDGET = 16384
# Budget per effort level, for models with budget-based extended thinking
EFFORT_BUDGETS = {"low": 2048, "medium": 8192, "high": 16384, "xhigh": 32768, "max": 65536}

# Models whose thinking is adaptive (steered by output_config.effort, not a
# budget; "enabled" with budget_tokens is refused): Opus 4.6+, Sonnet 4.6+,
# and every 5.x family model
_ADAPTIVE = re.compile(
    r"claude-(?:(?:fable|mythos)-|(?:opus|sonnet|haiku)-5|opus-4-[6-9]|sonnet-4-[6-9])"
)
# Budget-thinking models that still take an effort level (up to high)
_EFFORT_WITH_BUDGET = re.compile(r"claude-opus-4-5")


def uses_adaptive_thinking(model: str) -> bool:
    """Whether the model thinks adaptively (effort-steered) rather than with a budget."""
    return bool(_ADAPTIVE.search((model or "").lower().replace(".", "-")))


FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    "tool_use": "tool_calls",
}
# Server-side error events that mean "try again or elsewhere"
UNAVAILABLE_ERRORS = {"overloaded_error", "api_error", "rate_limit_error", "timeout_error"}
THINKING_TYPES = ("thinking", "redacted_thinking")

_sleep: Callable[[float], None] = time.sleep


def _ignore(_text: str) -> None:
    pass


class AnthropicChatClient:
    """Chat client for Anthropic's native Messages API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        extra_headers: Optional[Dict[str, str]] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        cache_breakpoints: bool = False,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int = DEFAULT_REQUEST_RETRIES,
        transport: Optional[httpx.BaseTransport] = None,
        api_key_provider: Optional[Callable[[], Optional[str]]] = None,
        auth: str = "api_key",
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        # Called for each request when the key is a short-lived token
        self.api_key_provider = api_key_provider
        # "bearer": Authorization: Bearer (Google Cloud), else x-api-key
        self.auth = auth
        self.extra_headers = {k: v for k, v in (extra_headers or {}).items() if v}
        self.extra_body = dict(extra_body or {})
        self.cache_breakpoints = cache_breakpoints
        self.max_retries = max(0, max_retries)
        # Context size of the model, when known (named models can set it)
        self.context_window: Optional[int] = None
        # Short connect timeout so an unreachable endpoint fails over fast; the
        # read timeout applies to each streamed chunk, not the whole answer
        options: Dict[str, Any] = {"timeout": httpx.Timeout(timeout, connect=10.0)}
        if transport is not None:
            options["transport"] = transport
        else:
            from joshu.core.llm_client import warm_ssl_context

            options["verify"] = warm_ssl_context()
        # One client for the session: connections (and their TLS handshakes) are reused
        self._http = httpx.Client(**options)

    @property
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        return f"{base}/messages" if base.endswith("/v1") else f"{base}/v1/messages"

    # ---------------------------------------------------------------- public

    def complete(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        *,
        max_tokens: int = 4096,
        temperature: float = 0.1,
        on_text: Optional[Callable[[str], None]] = None,
        on_reasoning: Optional[Callable[[str], None]] = None,
        thinking: Optional[bool] = None,
        effort: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> AssistantTurn:
        """
        Run one completion (always streamed).

        Adaptive models (uses_adaptive_thinking) think on their own; `effort`
        (low ... max) goes in output_config, and thinking is never sent as
        disabled (some of them refuse it). Older models use budget thinking:
        on when an effort is given (or `thinking=True`), with a budget that
        grows with the level, and off otherwise. An explicit `thinking=False`
        wins.
        """
        if uses_adaptive_thinking(self.model):
            payload = self._payload(
                messages, tools, max_tokens, temperature, False, effort=effort, adaptive=True
            )
            return self._send(payload, on_text or _ignore, on_reasoning, timeout)
        use_thinking = (
            thinking is not False
            and (effort in EFFORT_BUDGETS or thinking is True)
            and max_tokens > MIN_THINKING_BUDGET
        )
        payload = self._payload(
            messages, tools, max_tokens, temperature, use_thinking, effort=effort
        )
        return self._send(payload, on_text or _ignore, on_reasoning, timeout)

    # --------------------------------------------------------------- request

    def _payload(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        max_tokens: int,
        temperature: float,
        use_thinking: bool,
        effort: Optional[str] = None,
        adaptive: bool = False,
    ) -> Dict[str, Any]:
        system, converted = convert_messages(messages, include_thinking=use_thinking or adaptive)
        payload: Dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": converted,
            "stream": True,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = convert_tools(tools)
        if adaptive:
            # Thinking may happen on any call: no temperature (only the default is allowed)
            if effort in EFFORT_BUDGETS:
                payload["output_config"] = {"effort": effort}
        elif use_thinking:
            wanted = EFFORT_BUDGETS.get(effort or "", MAX_THINKING_BUDGET)
            budget = min(wanted, max(MIN_THINKING_BUDGET, max_tokens // 2))
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
            if effort in EFFORT_BUDGETS and _EFFORT_WITH_BUDGET.search(self.model):
                capped = effort if effort in ("low", "medium") else "high"
                payload["output_config"] = {"effort": capped}
            # The API only allows the default temperature while thinking
        else:
            payload["temperature"] = min(max(float(temperature), 0.0), 1.0)
        if self.cache_breakpoints:
            add_cache_breakpoints(payload)
        if self.extra_body:
            payload = _merged(payload, self.extra_body)
        return payload

    def _headers(self) -> Dict[str, str]:
        if self.api_key_provider is not None:
            self.api_key = self.api_key_provider() or self.api_key
        auth = (
            {"authorization": f"Bearer {self.api_key}"}
            if self.auth == "bearer"
            else {"x-api-key": self.api_key}
        )
        return {
            **auth,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
            **self.extra_headers,
        }

    # ------------------------------------------------------------- transport

    def _send(
        self,
        payload: Dict[str, Any],
        on_text: Callable[[str], None],
        on_reasoning: Optional[Callable[[str], None]],
        timeout: Optional[float],
    ) -> AssistantTurn:
        options: Dict[str, Any] = {}
        if timeout is not None:  # passing None would switch the timeout off
            options["timeout"] = httpx.Timeout(timeout, connect=10.0)
        attempt = 0
        while True:
            streaming = False
            try:
                with self._http.stream(
                    "POST", self.endpoint, headers=self._headers(), json=payload, **options
                ) as response:
                    if response.status_code >= 400:
                        response.read()
                        error = self._http_error(response)
                        if response.status_code in RETRY_STATUS and attempt < self.max_retries:
                            _sleep(_retry_delay(response, attempt))
                            attempt += 1
                            continue
                        raise error
                    streaming = True
                    return self._read_events(response, on_text, on_reasoning)
            except LLMError:
                raise
            except httpx.TransportError as e:
                if not streaming and attempt < self.max_retries:
                    _sleep(_retry_delay(None, attempt))
                    attempt += 1
                    continue
                raise LLMError(
                    f"{self.model} at {self.base_url} request failed: {_describe(e)}",
                    unreachable=True,
                ) from e

    def _http_error(self, response: httpx.Response) -> LLMError:
        status = response.status_code
        message = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                inner = body.get("error")
                message = str(inner.get("message") if isinstance(inner, dict) else inner or "")
        except ValueError:
            message = response.text
        message = " ".join(message.split())
        if len(message) > 300:
            message = message[:297] + "..."
        label = {401: "unauthorized (check the API key)", 429: "rate limited"}.get(status, "")
        head = f"HTTP {status}" + (f" {label}" if label else "")
        detail = f"{head}: {message}" if message else head
        return LLMError(
            f"{self.model} at {self.base_url} request failed: {detail}",
            unavailable=status in UNAVAILABLE_STATUS,
        )

    # ------------------------------------------------------------- streaming

    def _read_events(
        self,
        response: httpx.Response,
        on_text: Callable[[str], None],
        on_reasoning: Optional[Callable[[str], None]],
    ) -> AssistantTurn:
        blocks: Dict[int, Dict[str, Any]] = {}
        text_parts: List[str] = []
        usage: Dict[str, int] = {}
        stop_reason: Optional[str] = None
        started = False

        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw:
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            kind = event.get("type")

            if kind == "message_start":
                started = True
                _merge_usage(usage, (event.get("message") or {}).get("usage"))
            elif kind == "content_block_start":
                index = int(event.get("index", len(blocks)))
                block = event.get("content_block") or {}
                state = _new_block(block)
                blocks[index] = state
                if state["type"] == "text" and block.get("text"):
                    text_parts.append(block["text"])
                    on_text(block["text"])
            elif kind == "content_block_delta":
                index = int(event.get("index", 0))
                state = blocks.setdefault(index, {"type": "text"})
                delta = event.get("delta") or {}
                delta_type = delta.get("type")
                if delta_type == "text_delta":
                    text = delta.get("text") or ""
                    if text:
                        text_parts.append(text)
                        on_text(text)
                elif delta_type == "thinking_delta":
                    thought = delta.get("thinking") or ""
                    state["thinking"] = state.get("thinking", "") + thought
                    if thought and on_reasoning is not None:
                        on_reasoning(thought)
                elif delta_type == "signature_delta":
                    state["signature"] = state.get("signature", "") + (delta.get("signature") or "")
                elif delta_type == "input_json_delta":
                    state["json"] = state.get("json", "") + (delta.get("partial_json") or "")
            elif kind == "message_delta":
                stop_reason = (event.get("delta") or {}).get("stop_reason") or stop_reason
                _merge_usage(usage, event.get("usage"))
            elif kind == "error":
                raise self._stream_error(event.get("error") or {})

        if not started:
            raise LLMError(
                f"{self.model} at {self.base_url} request failed: the stream was empty",
                unavailable=True,
            )

        tool_calls: List[ToolCall] = []
        thinking_blocks: List[Dict[str, Any]] = []
        for index in sorted(blocks):
            state = blocks[index]
            if state["type"] == "tool_use" and state.get("name"):
                tool_calls.append(
                    ToolCall(
                        id=state.get("id") or f"call_{index}",
                        name=state["name"],
                        arguments=state.get("json") or "{}",
                    )
                )
            elif state["type"] == "thinking" and state.get("signature"):
                thinking_blocks.append(
                    {
                        "type": "thinking",
                        "thinking": state.get("thinking", ""),
                        "signature": state["signature"],
                    }
                )
            elif state["type"] == "redacted_thinking":
                thinking_blocks.append({"type": "redacted_thinking", "data": state.get("data", "")})

        return AssistantTurn(
            content="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=FINISH_REASONS.get(stop_reason or "", stop_reason),
            usage=_usage_dict(usage),
            thinking_blocks=thinking_blocks,
        )

    def _stream_error(self, error: Dict[str, Any]) -> LLMError:
        kind = str(error.get("type") or "error")
        message = " ".join(str(error.get("message") or "").split())
        return LLMError(
            f"{self.model} at {self.base_url} request failed: {kind}: {message}".rstrip(": "),
            unavailable=kind in UNAVAILABLE_ERRORS,
        )


# ------------------------------------------------------------------ helpers


def _retry_delay(response: Optional[httpx.Response], attempt: int) -> float:
    """Retry-After when the server sends one, else exponential backoff."""
    if response is not None:
        try:
            return min(float(response.headers["retry-after"]), MAX_RETRY_AFTER)
        except (KeyError, ValueError):
            pass
    return min(0.5 * (2**attempt), MAX_BACKOFF)


def _describe(error: Exception) -> str:
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def _new_block(block: Dict[str, Any]) -> Dict[str, Any]:
    kind = block.get("type")
    if kind == "tool_use":
        return {"type": "tool_use", "id": block.get("id", ""), "name": block.get("name", "")}
    if kind == "thinking":
        return {
            "type": "thinking",
            "thinking": block.get("thinking") or "",
            "signature": block.get("signature") or "",
        }
    if kind == "redacted_thinking":
        return {"type": "redacted_thinking", "data": block.get("data") or ""}
    return {"type": "text"}


def _merge_usage(total: Dict[str, int], reported: Any) -> None:
    """Usage fields as the stream reports them (later events carry cumulative values)."""
    if not isinstance(reported, dict):
        return
    for key in (
        "input_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
    ):
        value = reported.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            total[key] = value


def _usage_dict(usage: Dict[str, int]) -> Dict[str, int]:
    """The agent's usage shape: prompt tokens include what the cache created and served."""
    cached = usage.get("cache_read_input_tokens", 0)
    prompt = usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0) + cached
    completion = usage.get("output_tokens", 0)
    result = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cached > 0:
        result["cached_tokens"] = cached
    written = usage.get("cache_creation_input_tokens", 0)
    if written > 0:
        result["cache_write_tokens"] = written
    return result


# ------------------------------------------------------------- translation


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


def _image_block(url: str) -> Dict[str, Any]:
    if url.startswith("data:"):
        header, _, data = url[5:].partition(",")
        media_type = header.split(";")[0] or "image/png"
        return {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }
    return {"type": "image", "source": {"type": "url", "url": url}}


def _user_blocks(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks: List[Dict[str, Any]] = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and part.get("text"):
            blocks.append({"type": "text", "text": str(part["text"])})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url")
            if url:
                blocks.append(_image_block(str(url)))
    return blocks


def _tool_input(arguments: Any) -> Dict[str, Any]:
    try:
        value = json.loads(arguments) if isinstance(arguments, str) and arguments.strip() else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _append(
    out: List[Tuple[str, List[Dict[str, Any]]]], role: str, blocks: List[Dict[str, Any]]
) -> None:
    """Add a message; consecutive messages of one role are merged (the API wants alternation)."""
    if out and out[-1][0] == role:
        merged = out[-1][1] + blocks
        if role == "user":  # tool results must come first in a user message
            merged.sort(key=lambda block: block["type"] != "tool_result")
        out[-1] = (role, merged)
    else:
        out.append((role, list(blocks)))


def convert_messages(
    messages: List[Dict[str, Any]], include_thinking: bool = False
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    OpenAI-format messages as (system blocks, Anthropic messages). Only the
    standard fields are read, so Joshu's own `_` keys never go out; the signed
    thinking blocks kept under `_thinking_blocks` are replayed when asked.
    """
    system: List[Dict[str, Any]] = []
    out: List[Tuple[str, List[Dict[str, Any]]]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            text = _text_of(content)
            if text:
                system.append({"type": "text", "text": text})
        elif role == "user":
            _append(
                out, "user", _user_blocks(content) or [{"type": "text", "text": "(empty message)"}]
            )
        elif role == "assistant":
            body: List[Dict[str, Any]] = []
            text = _text_of(content)
            if text:
                body.append({"type": "text", "text": text})
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                body.append(
                    {
                        "type": "tool_use",
                        "id": call.get("id", ""),
                        "name": function.get("name", ""),
                        "input": _tool_input(function.get("arguments")),
                    }
                )
            if not body:
                continue
            if include_thinking:
                saved = [
                    dict(block)
                    for block in message.get("_thinking_blocks") or []
                    if isinstance(block, dict) and block.get("type") in THINKING_TYPES
                ]
                body = saved + body
            _append(out, "assistant", body)
        elif role == "tool":
            result = _text_of(content) or "(no output)"
            _append(
                out,
                "user",
                [
                    {
                        "type": "tool_result",
                        "tool_use_id": message.get("tool_call_id", ""),
                        "content": result,
                    }
                ],
            )
    return system, [{"role": role, "content": blocks} for role, blocks in out]


def convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """OpenAI `function` tool definitions as Anthropic tools."""
    converted = []
    for tool in tools:
        function = tool.get("function") or tool
        converted.append(
            {
                "name": function.get("name", ""),
                "description": function.get("description", ""),
                "input_schema": function.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return converted


def add_cache_breakpoints(payload: Dict[str, Any]) -> None:
    """
    Mark the cacheable prefix in place: the last system block (system prompt),
    the last tool (all tool definitions) and the last block of the last message
    (the whole conversation so far). That is three of the four breakpoints the
    API allows, and the last one moves forward with every request of a loop.
    """
    if payload.get("system"):
        payload["system"][-1]["cache_control"] = dict(EPHEMERAL)
    if payload.get("tools"):
        payload["tools"][-1]["cache_control"] = dict(EPHEMERAL)
    messages = payload.get("messages") or []
    if messages:
        for block in reversed(messages[-1]["content"]):
            if block.get("type") not in THINKING_TYPES:  # thinking blocks can't carry it
                block["cache_control"] = dict(EPHEMERAL)
                break
