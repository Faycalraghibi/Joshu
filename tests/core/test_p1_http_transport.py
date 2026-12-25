"""Tests for Phase 1 shared HTTP transport, client close(), ChatClient protocol, and model ID normalization."""

from __future__ import annotations

import inspect
import json
import subprocess
import sys
from types import SimpleNamespace
from typing import List
from unittest.mock import MagicMock, patch

import httpx
import pytest

from joshu.core import (
    anthropic_client,
    costs,
    http_transport,
    llm_client,
    openai_responses_client,
)
from joshu.core.anthropic_client import AnthropicChatClient
from joshu.core.http_transport import (
    MAX_BACKOFF,
    MAX_RETRY_AFTER,
    build_httpx_client,
    describe_error,
    extract_error_message,
    format_http_error_detail,
    http_error,
    ignore_text,
    retry_delay,
    send_with_retries,
    text_of,
)
from joshu.core.llm_client import (
    ChatClient,
    FallbackChatClient,
    LLMError,
    OpenAIChatClient,
)
from joshu.core.model_catalog import known_context_window, normalize_model_id
from joshu.core.openai_responses_client import OpenAIResponsesClient

# ----------------------------------------------------------- http_transport


def test_retry_delay_exponential_backoff_and_retry_after():
    assert retry_delay(None, 0) == 0.5
    assert retry_delay(None, 1) == 1.0
    assert retry_delay(None, 2) == 2.0
    assert retry_delay(None, 10) == MAX_BACKOFF

    resp = httpx.Response(429, headers={"retry-after": "4.5"})
    assert retry_delay(resp, 0) == 4.5

    capped = httpx.Response(429, headers={"retry-after": "999"})
    assert retry_delay(capped, 0) == MAX_RETRY_AFTER

    negative = httpx.Response(429, headers={"retry-after": "-5"})
    assert retry_delay(negative, 0) == 0.0

    non_numeric = httpx.Response(429, headers={"retry-after": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert retry_delay(non_numeric, 1) == 1.0


def test_describe_error_and_text_helpers():
    assert describe_error(RuntimeError("boom")) == "RuntimeError: boom"
    assert describe_error(RuntimeError()) == "RuntimeError"

    assert text_of("hello") == "hello"
    assert (
        text_of(
            [
                {"type": "text", "text": "line 1"},
                {"type": "image_url", "image_url": {"url": "https://example.test/x.png"}},
                {"type": "text", "text": "line 2"},
            ]
        )
        == "line 1\nline 2"
    )
    assert text_of(None) == ""
    assert ignore_text("anything") is None


def test_error_message_extraction_and_formatting():
    assert extract_error_message({"error": {"message": "bad token"}}) == "bad token"
    assert extract_error_message({"error": "overloaded"}) == "overloaded"
    assert extract_error_message({"message": "rate limited", "user_id": "secret"}) == "rate limited"
    assert extract_error_message({"error": {}}, fallback="fallback msg") == "fallback msg"
    assert extract_error_message(None, fallback="fallback msg") == "fallback msg"

    assert (
        format_http_error_detail(401, "invalid key")
        == "HTTP 401 unauthorized (check the API key): invalid key"
    )
    assert format_http_error_detail(429, "  too\n many\trequests ") == (
        "HTTP 429 rate limited: too many requests"
    )
    assert format_http_error_detail(500, "") == "HTTP 500"

    long_msg = "x" * 400
    formatted = format_http_error_detail(500, long_msg)
    assert formatted.startswith("HTTP 500: ")
    assert formatted.endswith("...")
    assert len(formatted) == len("HTTP 500: ") + 300


def test_http_error_handles_json_and_plain_text():
    json_resp = httpx.Response(
        503,
        content=json.dumps({"error": {"message": "service busy"}}).encode("utf-8"),
    )
    err = http_error(
        json_resp,
        model="claude-sonnet-4-5",
        base_url="https://api.example.test",
        unavailable_status={503},
    )
    assert err.unavailable is True
    assert err.unreachable is False
    assert "HTTP 503: service busy" in str(err)

    text_resp = httpx.Response(400, content=b"<html>bad   request</html>")
    err2 = http_error(
        text_resp,
        model="gpt-5",
        base_url="https://api.example.test",
        unavailable_status={503},
    )
    assert err2.unavailable is False
    assert "HTTP 400: <html>bad request</html>" in str(err2)


def test_build_httpx_client_uses_transport_or_warm_ssl_context():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b"ok"))
    client = build_httpx_client(30.0, transport=transport)
    try:
        assert client.timeout.connect == 10.0
        assert client.timeout.read == 30.0
    finally:
        client.close()

    fake_ctx = object()
    with (
        patch("joshu.core.llm_client.warm_ssl_context", return_value=fake_ctx) as mock_ssl,
        patch("httpx.Client") as mock_client_cls,
    ):
        build_httpx_client(45.0)
        mock_ssl.assert_called_once()
        assert mock_client_cls.call_args.kwargs["verify"] is fake_ctx


def test_send_with_retries_retries_http_and_refreshes_headers():
    seen_auth: List[str] = []
    sleeps: List[float] = []
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen_auth.append(request.headers["authorization"])
        if calls == 1:
            return httpx.Response(
                429,
                headers={"retry-after": "2"},
                content=json.dumps({"error": {"message": "slow down"}}).encode("utf-8"),
            )
        return httpx.Response(200, content=b"stream-body")

    tokens = iter(["tok-1", "tok-2"])
    client = build_httpx_client(10.0, transport=httpx.MockTransport(handler))
    try:
        result = send_with_retries(
            client,
            endpoint="https://api.example.test/v1/messages",
            headers=lambda: {"authorization": f"Bearer {next(tokens)}"},
            payload={"hello": "world"},
            read_events=lambda resp: resp.read().decode("utf-8"),
            model="test-model",
            base_url="https://api.example.test",
            retry_status={429, 503},
            unavailable_status={429, 503},
            max_retries=2,
            timeout=5.0,
            sleep_fn=sleeps.append,
        )
    finally:
        client.close()

    assert result == "stream-body"
    assert seen_auth == ["Bearer tok-1", "Bearer tok-2"]
    assert sleeps == [2.0]


def test_send_with_retries_transport_error_before_and_during_stream():
    sleeps: List[float] = []
    attempts = 0

    def flaky_connect(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("reset", request=request)
        return httpx.Response(200, content=b"recovered")

    client = build_httpx_client(10.0, transport=httpx.MockTransport(flaky_connect))
    try:
        out = send_with_retries(
            client,
            endpoint="https://api.example.test/v1/responses",
            headers={"content-type": "application/json"},
            payload={},
            read_events=lambda resp: resp.read().decode("utf-8"),
            model="gpt-5",
            base_url="https://api.example.test",
            retry_status={500},
            unavailable_status={500},
            max_retries=2,
            sleep_fn=sleeps.append,
        )
    finally:
        client.close()

    assert out == "recovered"
    assert attempts == 2
    assert sleeps == [0.5]

    # Mid-stream transport error must NOT retry (partial output could already be shown)
    stream_attempts = 0
    stream_sleeps: List[float] = []

    def ok_response(request: httpx.Request) -> httpx.Response:
        nonlocal stream_attempts
        stream_attempts += 1
        return httpx.Response(200, content=b"partial")

    def explode_mid_stream(resp: httpx.Response) -> str:
        raise httpx.ReadTimeout("dropped mid-stream", request=resp.request)

    client2 = build_httpx_client(10.0, transport=httpx.MockTransport(ok_response))
    try:
        with pytest.raises(LLMError) as info:
            send_with_retries(
                client2,
                endpoint="https://api.example.test/v1/responses",
                headers={},
                payload={},
                read_events=explode_mid_stream,
                model="gpt-5",
                base_url="https://api.example.test",
                retry_status={500},
                unavailable_status={500},
                max_retries=3,
                sleep_fn=stream_sleeps.append,
            )
    finally:
        client2.close()

    assert info.value.unreachable is True
    assert stream_attempts == 1
    assert stream_sleeps == []


def test_openai_responses_retry_uses_module_sleep_monkeypatch(monkeypatch):
    waits: List[float] = []
    monkeypatch.setattr(openai_responses_client, "_sleep", waits.append)
    replies = iter(
        [
            httpx.Response(
                429,
                headers={"retry-after": "1.5"},
                content=json.dumps({"error": {"message": "slow"}}).encode("utf-8"),
            ),
            httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=(
                    b'data: {"type": "response.output_text.delta", "delta": "hi"}\n\n'
                    b'data: {"type": "response.completed", "response": {"usage": {}}}\n\n'
                ),
            ),
        ]
    )
    client = OpenAIResponsesClient(
        "https://api.openai.com/v1",
        "sk-test",
        "gpt-5",
        transport=httpx.MockTransport(lambda req: next(replies)),
        max_retries=1,
    )
    try:
        turn = client.complete([{"role": "user", "content": "hi"}])
    finally:
        client.close()
    assert turn.content == "hi"
    assert waits == [1.5]


def test_http_transport_and_costs_do_not_eagerly_import_httpx():
    code = (
        "import sys\n"
        "import joshu.core.http_transport\n"
        "import joshu.core.costs\n"
        "import joshu.core.llm_client\n"
        "assert 'httpx' not in sys.modules, 'httpx was eagerly imported'\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ------------------------------------------------------------------ close()


def test_anthropic_and_responses_clients_close_safely():
    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=b""))
    ant = AnthropicChatClient("https://api.anthropic.com", "k", "m", transport=transport)
    resp = OpenAIResponsesClient("https://api.openai.com/v1", "k", "m", transport=transport)

    assert not ant._http.is_closed
    assert not resp._http.is_closed

    ant.close()
    resp.close()
    assert ant._http.is_closed
    assert resp._http.is_closed

    # Idempotent and safe even on uninitialized instances
    ant.close()
    resp.close()
    AnthropicChatClient.__new__(AnthropicChatClient).close()
    OpenAIResponsesClient.__new__(OpenAIResponsesClient).close()


def test_openai_and_fallback_clients_close_safely():
    openai_client = OpenAIChatClient.__new__(OpenAIChatClient)
    inner = MagicMock()
    openai_client._client = inner
    openai_client.close()
    inner.close.assert_called_once()

    # Safe when _client lacks close() or raises
    broken = OpenAIChatClient.__new__(OpenAIChatClient)
    broken._client = SimpleNamespace(close=MagicMock(side_effect=RuntimeError("boom")))
    broken.close()

    OpenAIChatClient.__new__(OpenAIChatClient).close()

    # FallbackChatClient closes all clients even if one fails or has no close()
    c1 = MagicMock(model="m1")
    c2 = MagicMock(model="m2")
    c2.close.side_effect = RuntimeError("c2 failed")
    c3 = SimpleNamespace(model="m3")  # no close() method
    c4 = MagicMock(model="m4")

    fb = FallbackChatClient([c1, c2, c3, c4])
    fb.close()

    c1.close.assert_called_once()
    c2.close.assert_called_once()
    c4.close.assert_called_once()


# --------------------------------------------------------- ChatClient proto


def test_chat_client_protocol_declares_context_window_and_complete_options():
    assert "context_window" in ChatClient.__annotations__
    sig = inspect.signature(ChatClient.complete)
    for name in ("thinking", "effort", "timeout"):
        assert name in sig.parameters
        assert sig.parameters[name].default is None


# ------------------------------------------------------- normalize_model_id


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, ""),
        ("", ""),
        ("  CLAUDE-SONNET-5  ", "claude-sonnet-5"),
        ("anthropic/claude-sonnet-4.6", "claude-sonnet-4-6"),
        ("anthropic.claude-haiku-5-5", "claude-haiku-5-5"),
        ("global.anthropic.claude-fable-5-2", "claude-fable-5-2"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "claude-sonnet-4-5"),
        ("eu-west-1.anthropic.claude-opus-4.6-v1:0", "claude-opus-4-6"),
        ("claude-opus-4-1@20250805", "claude-opus-4-1"),
        ("claude-sonnet-4-5-20250929", "claude-sonnet-4-5"),
        ("claude-opus-4-6-latest", "claude-opus-4-6"),
        ("gpt-5.4", "gpt-5-4"),
        ("openai/gpt-5.4-mini", "gpt-5-4-mini"),
        ("gpt-4.1", "gpt-4-1"),
        ("o3", "o3"),
        ("google/gemini-2.5-pro", "gemini-2-5-pro"),
        ("models/gemini-3.5-flash-lite", "gemini-3-5-flash-lite"),
    ],
)
def test_normalize_model_id_consistency(raw, expected):
    assert normalize_model_id(raw) == expected
    if raw is not None:
        assert costs._normalize(raw) == expected


def test_context_window_and_pricing_share_normalization():
    variants = [
        "claude-sonnet-4-6",
        "anthropic/claude-sonnet-4.6",
        "us.anthropic.claude-sonnet-4-6-20260101-v1:0",
        "claude-sonnet-4-6@20260101",
    ]
    for variant in variants:
        assert known_context_window(variant) == 1_000_000
        assert costs.price_for(variant) == costs.BUILTIN_PRICES["claude-sonnet-4-6"]

    # Re-exported compatibility aliases remain importable
    assert anthropic_client._retry_delay is http_transport.retry_delay
    assert openai_responses_client._retry_delay is http_transport.retry_delay
    assert llm_client._describe_error(
        SimpleNamespace(status_code=401, body={"error": {"message": "x"}})
    ) == ("HTTP 401 unauthorized (check the API key): x")
