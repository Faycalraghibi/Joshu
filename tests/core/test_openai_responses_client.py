"""Native OpenAI Responses API client: translation, SSE streaming, reasoning, usage, errors."""

import json
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from joshu.core import openai_responses_client
from joshu.core.llm_client import (
    FallbackChatClient,
    LLMError,
    OpenAIChatClient,
    create_chat_client,
    is_context_overflow,
    note_message,
)
from joshu.core.openai_responses_client import OpenAIResponsesClient
from joshu.core.providers import BUILTIN_PROVIDERS, ProviderError, get_providers


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(openai_responses_client, "_sleep", lambda seconds: None)


def sse(*events: Dict[str, Any]) -> bytes:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode("utf-8")


def text_events(
    *chunks: str,
    input_tokens: int = 20,
    output_tokens: int = 8,
    cached_tokens: int = 0,
    incomplete_reason: Optional[str] = None,
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = [
        {"type": "response.created", "response": {"id": "resp_1", "status": "in_progress"}}
    ]
    for chunk in chunks:
        events.append({"type": "response.output_text.delta", "delta": chunk})
    usage: Dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": input_tokens + output_tokens,
    }
    if cached_tokens:
        usage["input_tokens_details"] = {"cached_tokens": cached_tokens}
    if incomplete_reason:
        events.append(
            {
                "type": "response.incomplete",
                "response": {
                    "id": "resp_1",
                    "status": "incomplete",
                    "incomplete_details": {"reason": incomplete_reason},
                    "usage": usage,
                },
            }
        )
    else:
        events.append(
            {
                "type": "response.completed",
                "response": {"id": "resp_1", "status": "completed", "usage": usage},
            }
        )
    return events


class Server:
    """MockTransport handler that records requests and replays a response."""

    def __init__(self, body: Optional[bytes] = None, status: int = 200, handler=None):
        self.requests: List[httpx.Request] = []
        self.body = body if body is not None else sse(*text_events("ok"))
        self.status = status
        self.handler: Optional[Callable[[httpx.Request], httpx.Response]] = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.handler is not None:
            return self.handler(request)
        headers = {
            "content-type": "text/event-stream" if self.status == 200 else "application/json"
        }
        return httpx.Response(self.status, content=self.body, headers=headers)

    @property
    def payload(self) -> Dict[str, Any]:
        return json.loads(self.requests[-1].content)


def make_client(server: Server, **kwargs) -> OpenAIResponsesClient:
    kwargs.setdefault("max_retries", 0)
    return OpenAIResponsesClient(
        "https://api.openai.com/v1",
        "sk-test",
        "gpt-5",
        transport=httpx.MockTransport(server),
        **kwargs,
    )


def error_body(code: str, message: str) -> bytes:
    return json.dumps({"error": {"code": code, "message": message}}).encode("utf-8")


# ------------------------------------------------------------------ request


def test_request_goes_to_responses_endpoint_with_bearer_header():
    server = Server()
    make_client(server).complete([{"role": "user", "content": "hi"}], max_tokens=512)

    req = server.requests[0]
    assert str(req.url) == "https://api.openai.com/v1/responses"
    assert req.headers["authorization"] == "Bearer sk-test"
    assert req.headers["content-type"] == "application/json"
    assert server.payload["stream"] is True
    assert server.payload["model"] == "gpt-5"
    assert server.payload["max_output_tokens"] == 512


def test_system_messages_become_top_level_instructions():
    server = Server()
    make_client(server).complete(
        [
            {"role": "system", "content": "be concise"},
            {"role": "user", "content": "hello"},
        ]
    )
    assert server.payload["instructions"] == "be concise"
    assert server.payload["input"] == [
        {"role": "user", "content": [{"type": "input_text", "text": "hello"}]}
    ]


def test_user_multimodal_images_are_translated():
    server = Server()
    img = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    make_client(server).complete(
        [{"role": "user", "content": [{"type": "text", "text": "see"}, img]}]
    )

    assert server.payload["input"] == [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": "see"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        }
    ]


def test_assistant_tool_calls_and_tool_outputs_translate_to_responses_items():
    server = Server()
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "read a.py"},
        {
            "role": "assistant",
            "content": "Checking.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "print(1)"},
        note_message("[Note] carry on"),
    ]
    make_client(server).complete(messages)

    items = server.payload["input"]
    assert items == [
        {"role": "user", "content": [{"type": "input_text", "text": "read a.py"}]},
        {"role": "assistant", "content": [{"type": "output_text", "text": "Checking."}]},
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "read_file",
            "arguments": '{"path": "a.py"}',
        },
        {"type": "function_call_output", "call_id": "call_1", "output": "print(1)"},
        {"role": "user", "content": [{"type": "input_text", "text": "[Note] carry on"}]},
    ]
    assert "_note" not in json.dumps(server.payload)


def test_tools_are_translated_to_flat_responses_format():
    server = Server()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read a file",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        }
    ]
    make_client(server).complete([{"role": "user", "content": "hi"}], tools=tools)
    assert server.payload["tools"] == [
        {
            "type": "function",
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }
    ]


def test_high_effort_sets_reasoning_and_omits_temperature():
    server = Server()
    make_client(server).complete(
        [{"role": "user", "content": "solve"}], effort="high", temperature=0.2
    )
    assert server.payload["reasoning"] == {"effort": "high", "summary": "auto"}
    assert "temperature" not in server.payload


def test_default_and_thinking_false_omit_reasoning_and_send_temperature():
    for opts in ({}, {"thinking": False}, {"thinking": False, "effort": "high"}):
        server = Server()
        make_client(server).complete([{"role": "user", "content": "hi"}], temperature=0.3, **opts)
        assert "reasoning" not in server.payload
        assert server.payload["temperature"] == 0.3


# ---------------------------------------------------------------- streaming


def test_text_streams_and_usage_includes_cached_tokens():
    server = Server(
        sse(*text_events("Hel", "lo", input_tokens=100, output_tokens=15, cached_tokens=80))
    )
    seen: List[str] = []
    turn = make_client(server).complete([{"role": "user", "content": "hi"}], on_text=seen.append)

    assert seen == ["Hel", "lo"]
    assert turn.content == "Hello"
    assert turn.finish_reason == "stop"
    assert turn.usage == {
        "prompt_tokens": 100,
        "completion_tokens": 15,
        "total_tokens": 115,
        "cached_tokens": 80,
    }


def test_reasoning_summary_and_function_calls_stream():
    events = [
        {"type": "response.created", "response": {"id": "resp_2", "status": "in_progress"}},
        {"type": "response.reasoning_summary_text.delta", "delta": "Step 1. "},
        {"type": "response.reasoning_summary_text.delta", "delta": "Step 2."},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {
                "id": "fc_1",
                "type": "function_call",
                "call_id": "call_abc",
                "name": "read_file",
                "arguments": "",
            },
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 0,
            "delta": '{"path": ',
        },
        {
            "type": "response.function_call_arguments.delta",
            "item_id": "fc_1",
            "output_index": 0,
            "delta": '"a.py"}',
        },
        {
            "type": "response.function_call_arguments.done",
            "item_id": "fc_1",
            "output_index": 0,
            "arguments": '{"path": "a.py"}',
        },
        {
            "type": "response.completed",
            "response": {
                "id": "resp_2",
                "status": "completed",
                "usage": {"input_tokens": 50, "output_tokens": 20},
            },
        },
    ]
    reasoning: List[str] = []
    turn = make_client(Server(sse(*events))).complete(
        [{"role": "user", "content": "go"}], on_reasoning=reasoning.append
    )

    assert reasoning == ["Step 1. ", "Step 2."]
    assert turn.finish_reason == "tool_calls"
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("call_abc", "read_file", '{"path": "a.py"}')
    ]


def test_incomplete_max_output_tokens_maps_to_length():
    server = Server(sse(*text_events("partial", incomplete_reason="max_output_tokens")))
    turn = make_client(server).complete([{"role": "user", "content": "long"}])
    assert turn.content == "partial"
    assert turn.finish_reason == "length"


# ------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    "status, unavailable",
    [(400, False), (401, False), (403, False), (404, True), (429, True), (500, True), (503, True)],
)
def test_http_errors_classify_unavailable_accurately(status, unavailable):
    server = Server(error_body("api_error", "boom"), status=status)
    with pytest.raises(LLMError) as info:
        make_client(server).complete([{"role": "user", "content": "hi"}])
    assert info.value.unavailable is unavailable
    assert not info.value.unreachable
    assert f"HTTP {status}" in str(info.value)


def test_context_overflow_error_is_detected():
    server = Server(
        error_body("context_length_exceeded", "Your input exceeds the context window"), status=400
    )
    with pytest.raises(LLMError) as info:
        make_client(server).complete([{"role": "user", "content": "hi"}])
    assert is_context_overflow(info.value)


def test_transport_errors_are_unreachable_and_unavailable():
    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(LLMError) as info:
        make_client(Server(handler=timeout)).complete([{"role": "user", "content": "hi"}])
    assert info.value.unreachable and info.value.unavailable


def test_failed_event_in_stream_raises_llm_error():
    body = sse(
        {
            "type": "response.failed",
            "response": {
                "id": "resp_3",
                "status": "failed",
                "error": {"code": "server_error", "message": "upstream failure"},
            },
        }
    )
    with pytest.raises(LLMError) as info:
        make_client(Server(body)).complete([{"role": "user", "content": "hi"}])
    assert info.value.unavailable and "upstream failure" in str(info.value)


def test_transient_http_errors_retry_then_succeed():
    attempts = []

    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(429, content=error_body("rate_limit", "slow down"))
        return httpx.Response(200, content=sse(*text_events("ok")))

    turn = make_client(Server(handler=handler), max_retries=2).complete(
        [{"role": "user", "content": "hi"}]
    )
    assert turn.content == "ok" and len(attempts) == 2


# ------------------------------------------------------------------ routing


def test_openai_responses_preset_and_protocol_routing(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert "openai-responses" in BUILTIN_PROVIDERS
    assert BUILTIN_PROVIDERS["openai-responses"].protocol == "openai_responses"
    assert BUILTIN_PROVIDERS["openai"].protocol == "openai"

    client = create_chat_client("gpt-5", "openai-responses")
    assert isinstance(client, OpenAIResponsesClient)
    assert client.model == "gpt-5"

    chat_client = create_chat_client("gpt-4.1", "openai")
    assert isinstance(chat_client, OpenAIChatClient)


def test_custom_provider_can_opt_into_openai_responses_protocol():
    custom = get_providers(
        {"azure-resp": {"base_url": "https://example.test/v1", "protocol": "openai_responses"}}
    )
    assert custom["azure-resp"].protocol == "openai_responses"
    with pytest.raises(ProviderError, match="protocol"):
        get_providers({"bad": {"base_url": "https://example.test/v1", "protocol": "unknown"}})


def test_responses_client_works_in_fallback_chain(monkeypatch):
    from joshu.core.config import get_config_manager

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    config = get_config_manager()
    config.set("provider", "openai-responses")
    config.set("model", "gpt-5")
    config.set("models", {"chat": {"provider": "openai", "model": "gpt-4.1"}})
    config.set("fallback_providers", ["chat"])

    client = create_chat_client()
    assert isinstance(client, FallbackChatClient)
    assert isinstance(client.clients[0], OpenAIResponsesClient)
    assert isinstance(client.clients[1], OpenAIChatClient)
