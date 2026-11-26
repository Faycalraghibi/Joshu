"""
Native OpenAI Responses API client.

Talks to `POST <base_url>/responses` over httpx (no extra dependency) and
exposes the same `complete()` interface as `OpenAIChatClient` and
`AnthropicChatClient`, translating Joshu's OpenAI-chat conversation format to
Responses API `instructions` + `input` items and streaming SSE events back:

- `system` messages become top-level `instructions`;
- `user` messages become `input_text` / `input_image` content items;
- `assistant` text becomes an `output_text` message and each `tool_call`
  becomes a top-level `function_call` item;
- `tool` messages become top-level `function_call_output` items;
- `effort="high"` sends `reasoning: {"effort": "high", "summary": "auto"}`
  (omitting `temperature`) and streams `response.reasoning_summary_text.delta`
  via `on_reasoning`.
"""

from __future__ import annotations

import json
import logging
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

UNAVAILABLE_STATUS = FAILOVER_STATUS
RETRY_STATUS = {408, 409, 429, 500, 502, 503, 504}
MAX_BACKOFF = 8.0
MAX_RETRY_AFTER = 30.0
UNAVAILABLE_ERRORS = {
    "server_error",
    "rate_limit_exceeded",
    "overloaded",
    "timeout",
    "service_unavailable",
}

_sleep: Callable[[float], None] = time.sleep


def _ignore(_text: str) -> None:
    pass


class OpenAIResponsesClient:
    """Chat client for OpenAI's native Responses API."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        extra_headers: Optional[Dict[str, str]] = None,
        extra_body: Optional[Dict[str, Any]] = None,
        timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_retries: int = DEFAULT_REQUEST_RETRIES,
        transport: Optional[httpx.BaseTransport] = None,
    ) -> None:
        self.base_url = base_url
        self.model = model
        self.api_key = api_key
        self.extra_headers = {k: v for k, v in (extra_headers or {}).items() if v}
        self.extra_body = dict(extra_body or {})
        self.max_retries = max(0, max_retries)
        self.context_window: Optional[int] = None
        options: Dict[str, Any] = {"timeout": httpx.Timeout(timeout, connect=10.0)}
        if transport is not None:
            options["transport"] = transport
        else:
            from joshu.core.llm_client import warm_ssl_context

            options["verify"] = warm_ssl_context()
        self._http = httpx.Client(**options)

    @property
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        return base if base.endswith("/responses") else f"{base}/responses"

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
        """Run one Responses API completion (always streamed)."""
        from joshu.core.llm_client import EFFORT_LEVELS, openai_effort

        level = openai_effort(effort) if thinking is not False and effort in EFFORT_LEVELS else None
        payload = self._payload(messages, tools, max_tokens, temperature, level)
        return self._send(payload, on_text or _ignore, on_reasoning, timeout)

    # --------------------------------------------------------------- request

    def _payload(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]],
        max_tokens: int,
        temperature: float,
        reasoning_effort: Optional[str],
    ) -> Dict[str, Any]:
        instructions, input_items = convert_messages(messages)
        payload: Dict[str, Any] = {
            "model": self.model,
            "input": input_items,
            "max_output_tokens": max_tokens,
            "stream": True,
        }
        if instructions:
            payload["instructions"] = instructions
        if tools:
            payload["tools"] = convert_tools(tools)
        if reasoning_effort:
            payload["reasoning"] = {"effort": reasoning_effort, "summary": "auto"}
        else:
            payload["temperature"] = float(temperature)
        if self.extra_body:
            payload = _merged(payload, self.extra_body)
        return payload

    def _headers(self) -> Dict[str, str]:
        headers: Dict[str, str] = {"content-type": "application/json"}
        if self.api_key and self.api_key != "not-needed":
            headers["authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        return headers

    # ------------------------------------------------------------- transport

    def _send(
        self,
        payload: Dict[str, Any],
        on_text: Callable[[str], None],
        on_reasoning: Optional[Callable[[str], None]],
        timeout: Optional[float],
    ) -> AssistantTurn:
        options: Dict[str, Any] = {}
        if timeout is not None:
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
        text_parts: List[str] = []
        calls_by_key: Dict[str, Dict[str, str]] = {}
        call_order: List[str] = []
        usage: Dict[str, int] = {}
        finish_reason: Optional[str] = None
        saw_event = False

        for line in response.iter_lines():
            if not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if not raw or raw == "[DONE]":
                continue
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            saw_event = True
            kind = event.get("type")

            if kind == "response.output_text.delta":
                delta = event.get("delta") or ""
                if delta:
                    text_parts.append(delta)
                    on_text(delta)
            elif kind == "response.reasoning_summary_text.delta":
                delta = event.get("delta") or ""
                if delta and on_reasoning is not None:
                    on_reasoning(delta)
            elif kind == "response.output_item.added":
                item = event.get("item") or {}
                if isinstance(item, dict) and item.get("type") == "function_call":
                    key = str(item.get("id") or f"idx_{event.get('output_index', len(call_order))}")
                    if key not in calls_by_key:
                        call_order.append(key)
                    calls_by_key[key] = {
                        "call_id": str(
                            item.get("call_id") or item.get("id") or f"call_{len(call_order)}"
                        ),
                        "name": str(item.get("name") or ""),
                        "arguments": str(item.get("arguments") or ""),
                    }
            elif kind == "response.function_call_arguments.delta":
                key = str(event.get("item_id") or f"idx_{event.get('output_index', 0)}")
                slot = calls_by_key.get(key)
                if slot is not None:
                    slot["arguments"] += str(event.get("delta") or "")
            elif kind == "response.function_call_arguments.done":
                key = str(event.get("item_id") or f"idx_{event.get('output_index', 0)}")
                slot = calls_by_key.get(key)
                if slot is not None and event.get("arguments") is not None:
                    slot["arguments"] = str(event["arguments"])
            elif kind == "response.completed":
                resp = event.get("response") or {}
                usage = _usage_dict(resp.get("usage"))
            elif kind == "response.incomplete":
                resp = event.get("response") or {}
                usage = _usage_dict(resp.get("usage"))
                reason = (resp.get("incomplete_details") or {}).get("reason")
                if reason == "max_output_tokens":
                    finish_reason = "length"
            elif kind == "response.failed":
                resp = event.get("response") or {}
                raise self._stream_error(resp.get("error") or {})
            elif kind == "error":
                raise self._stream_error(event.get("error") or event)

        if not saw_event:
            raise LLMError(
                f"{self.model} at {self.base_url} request failed: the stream was empty",
                unavailable=True,
            )

        tool_calls = [
            ToolCall(
                id=calls_by_key[key]["call_id"],
                name=calls_by_key[key]["name"],
                arguments=calls_by_key[key]["arguments"] or "{}",
            )
            for key in call_order
            if calls_by_key[key]["name"]
        ]
        if finish_reason is None:
            finish_reason = "tool_calls" if tool_calls else "stop"

        return AssistantTurn(
            content="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )

    def _stream_error(self, error: Dict[str, Any]) -> LLMError:
        code = str(error.get("code") or error.get("type") or "error")
        message = " ".join(str(error.get("message") or "").split())
        detail = f"{code}: {message}".rstrip(": ")
        return LLMError(
            f"{self.model} at {self.base_url} request failed: {detail}",
            unavailable=code in UNAVAILABLE_ERRORS,
        )


# ------------------------------------------------------------------ helpers


def _retry_delay(response: Optional[httpx.Response], attempt: int) -> float:
    if response is not None:
        try:
            return min(float(response.headers["retry-after"]), MAX_RETRY_AFTER)
        except (KeyError, ValueError):
            pass
    return min(0.5 * (2**attempt), MAX_BACKOFF)


def _describe(error: Exception) -> str:
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def _usage_dict(reported: Any) -> Dict[str, int]:
    if not isinstance(reported, dict):
        return {}
    prompt = int(reported.get("input_tokens") or 0)
    completion = int(reported.get("output_tokens") or 0)
    total = int(reported.get("total_tokens") or (prompt + completion))
    result: Dict[str, int] = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
    }
    details = reported.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    if isinstance(cached, int) and cached > 0:
        result["cached_tokens"] = cached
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


def _user_content(content: Any) -> List[Dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "input_text", "text": content}]
    blocks: List[Dict[str, Any]] = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            text = str(part.get("text") or "")
            if text:
                blocks.append({"type": "input_text", "text": text})
        elif part.get("type") == "image_url":
            url = (part.get("image_url") or {}).get("url")
            if url:
                blocks.append({"type": "input_image", "image_url": str(url)})
    return blocks or [{"type": "input_text", "text": ""}]


def convert_messages(messages: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
    """Translate OpenAI-chat messages into Responses API `(instructions, input)`."""
    system_parts: List[str] = []
    items: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            text = _text_of(content)
            if text:
                system_parts.append(text)
        elif role == "user":
            items.append({"role": "user", "content": _user_content(content)})
        elif role == "assistant":
            text = _text_of(content)
            if text:
                items.append(
                    {"role": "assistant", "content": [{"type": "output_text", "text": text}]}
                )
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                items.append(
                    {
                        "type": "function_call",
                        "call_id": str(call.get("id") or ""),
                        "name": str(function.get("name") or ""),
                        "arguments": str(function.get("arguments") or "{}"),
                    }
                )
        elif role == "tool":
            items.append(
                {
                    "type": "function_call_output",
                    "call_id": str(message.get("tool_call_id") or ""),
                    "output": _text_of(content),
                }
            )
    return "\n\n".join(system_parts), items


def convert_tools(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Translate OpenAI-chat `function` tool definitions to Responses API flat format."""
    converted: List[Dict[str, Any]] = []
    for tool in tools:
        function = tool.get("function") or tool
        entry: Dict[str, Any] = {
            "type": "function",
            "name": str(function.get("name") or ""),
            "description": str(function.get("description") or ""),
            "parameters": function.get("parameters") or {"type": "object", "properties": {}},
        }
        converted.append(entry)
    return converted
