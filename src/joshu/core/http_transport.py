"""
Shared HTTP/SSE transport primitives for native LLM API clients.

Centralizes httpx client construction (with cached SSL context), retry/backoff
handling, HTTP/transport error formatting, and message text extraction shared
by `AnthropicChatClient`, `OpenAIResponsesClient`, and `OpenAIChatClient`.
"""

from __future__ import annotations

import time
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Collection,
    Dict,
    Optional,
    TypeVar,
    Union,
)

if TYPE_CHECKING:
    import httpx

    from joshu.core.llm_client import LLMError

T = TypeVar("T")

CONNECT_TIMEOUT = 10.0
MAX_BACKOFF = 8.0
MAX_RETRY_AFTER = 30.0


def ignore_text(_text: str) -> None:
    """No-op streaming text callback."""


def text_of(content: Any) -> str:
    """Extract plain text from a string or OpenAI-style multimodal content list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ).strip()
    return ""


def describe_error(error: Exception) -> str:
    """Short type-qualified description for a transport/client exception."""
    text = str(error)
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def extract_error_message(body: Any, fallback: str = "") -> str:
    """Extract a short provider error message from a parsed response body."""
    message = ""
    if isinstance(body, dict):
        inner = body.get("error")
        if isinstance(inner, dict):
            message = str(inner.get("message") or "")
        elif inner:
            message = str(inner)
        elif body.get("message"):
            message = str(body.get("message") or "")
    return message or fallback


def format_http_error_detail(status: int, message: str = "") -> str:
    """Format an HTTP status and truncated provider message into a compact string."""
    cleaned = " ".join(message.split())
    if len(cleaned) > 300:
        cleaned = cleaned[:297] + "..."
    label = {401: "unauthorized (check the API key)", 429: "rate limited"}.get(status, "")
    head = f"HTTP {status}" + (f" {label}" if label else "")
    return f"{head}: {cleaned}" if cleaned else head


def http_error(
    response: httpx.Response,
    *,
    model: str,
    base_url: str,
    unavailable_status: Collection[int],
) -> LLMError:
    """Build an `LLMError` from a non-2xx httpx response."""
    from joshu.core.llm_client import LLMError

    status = response.status_code
    try:
        body: Any = response.json()
        message = extract_error_message(body)
    except ValueError:
        message = response.text
    detail = format_http_error_detail(status, message)
    return LLMError(
        f"{model} at {base_url} request failed: {detail}",
        unavailable=status in unavailable_status,
    )


def retry_delay(response: Optional[httpx.Response], attempt: int) -> float:
    """Retry-After when the server sends one, else exponential backoff."""
    if response is not None:
        try:
            return max(0.0, min(float(response.headers["retry-after"]), MAX_RETRY_AFTER))
        except (KeyError, ValueError):
            pass
    return min(0.5 * (2**attempt), MAX_BACKOFF)


def build_httpx_client(
    timeout: float,
    transport: Optional[httpx.BaseTransport] = None,
) -> httpx.Client:
    """Build a session httpx.Client with short connect timeout and cached SSL context."""
    import httpx

    options: Dict[str, Any] = {"timeout": httpx.Timeout(timeout, connect=CONNECT_TIMEOUT)}
    if transport is not None:
        options["transport"] = transport
    else:
        from joshu.core.llm_client import warm_ssl_context

        options["verify"] = warm_ssl_context()
    return httpx.Client(**options)


def send_with_retries(
    client: httpx.Client,
    *,
    endpoint: str,
    headers: Union[Dict[str, str], Callable[[], Dict[str, str]]],
    payload: Dict[str, Any],
    read_events: Callable[[httpx.Response], T],
    model: str,
    base_url: str,
    retry_status: Collection[int],
    unavailable_status: Collection[int],
    max_retries: int,
    timeout: Optional[float] = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> T:
    """Stream a POST JSON request with retries on transient HTTP and transport errors."""
    import httpx

    from joshu.core.llm_client import LLMError

    options: Dict[str, Any] = {}
    if timeout is not None:  # passing None would switch the timeout off
        options["timeout"] = httpx.Timeout(timeout, connect=CONNECT_TIMEOUT)
    attempt = 0
    while True:
        streaming = False
        req_headers = headers() if callable(headers) else headers
        try:
            with client.stream(
                "POST", endpoint, headers=req_headers, json=payload, **options
            ) as response:
                if response.status_code >= 400:
                    response.read()
                    error = http_error(
                        response,
                        model=model,
                        base_url=base_url,
                        unavailable_status=unavailable_status,
                    )
                    if response.status_code in retry_status and attempt < max_retries:
                        sleep_fn(retry_delay(response, attempt))
                        attempt += 1
                        continue
                    raise error
                streaming = True
                return read_events(response)
        except LLMError:
            raise
        except httpx.TransportError as e:
            if not streaming and attempt < max_retries:
                sleep_fn(retry_delay(None, attempt))
                attempt += 1
                continue
            raise LLMError(
                f"{model} at {base_url} request failed: {describe_error(e)}",
                unreachable=True,
            ) from e
