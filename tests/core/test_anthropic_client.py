"""Native Anthropic Messages API client: translation, SSE streaming, caching, thinking, errors."""

import json
from typing import Any, Callable, Dict, List, Optional

import httpx
import pytest

from joshu.core import anthropic_client
from joshu.core.anthropic_client import AnthropicChatClient
from joshu.core.llm_client import (
    AssistantTurn,
    FallbackChatClient,
    LLMError,
    OpenAIChatClient,
    create_chat_client,
    note_message,
    wire_messages,
)
from joshu.core.providers import BUILTIN_PROVIDERS, get_providers

EPHEMERAL = {"type": "ephemeral"}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(anthropic_client, "_sleep", lambda seconds: None)


def sse(*events: Dict[str, Any]) -> bytes:
    return "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode("utf-8")


def message_start(input_tokens=10, cache_creation=0, cache_read=0, output_tokens=1):
    return {
        "type": "message_start",
        "message": {
            "id": "msg_1",
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_creation,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
            },
        },
    }


def text_events(*chunks: str, stop_reason="end_turn", output_tokens=5):
    events: List[Dict[str, Any]] = [
        message_start(),
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    ]
    for chunk in chunks:
        events.append(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": chunk},
            }
        )
    events += [
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason},
            "usage": {"output_tokens": output_tokens},
        },
        {"type": "message_stop"},
    ]
    return events


class Server:
    """A MockTransport handler that records requests and replays a response."""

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


def make_client(server: Server, **kwargs) -> AnthropicChatClient:
    kwargs.setdefault("max_retries", 0)
    return AnthropicChatClient(
        "https://api.anthropic.com",
        "sk-ant-test",
        "claude-sonnet-4-5",
        transport=httpx.MockTransport(server),
        **kwargs,
    )


def error_body(kind: str, message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": kind, "message": message}}).encode()


# ------------------------------------------------------------------ request


def test_request_goes_to_the_messages_endpoint_with_anthropic_headers():
    server = Server()
    make_client(server).complete([{"role": "user", "content": "hi"}])

    request = server.requests[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == "sk-ant-test"
    assert request.headers["anthropic-version"] == "2023-06-01"
    assert request.headers["content-type"] == "application/json"
    assert server.payload["stream"] is True
    assert server.payload["model"] == "claude-sonnet-4-5"


def test_base_url_ending_in_v1_still_reaches_the_messages_endpoint():
    server = Server()
    client = AnthropicChatClient(
        "https://api.anthropic.com/v1/",
        "k",
        "m",
        transport=httpx.MockTransport(server),
        max_retries=0,
    )
    client.complete([{"role": "user", "content": "hi"}])
    assert str(server.requests[0].url) == "https://api.anthropic.com/v1/messages"


def test_system_messages_become_top_level_system_blocks():
    server = Server()
    make_client(server).complete(
        [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hi"}]
    )
    assert server.payload["system"] == [{"type": "text", "text": "be brief"}]
    assert [m["role"] for m in server.payload["messages"]] == ["user"]


def test_cache_breakpoint_on_the_last_system_block_only_when_enabled():
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    plain, cached = Server(), Server()
    make_client(plain).complete(messages)
    make_client(cached, cache_breakpoints=True).complete(messages)

    assert "cache_control" not in plain.payload["system"][-1]
    assert cached.payload["system"][-1]["cache_control"] == EPHEMERAL


def test_user_images_are_translated_to_base64_sources():
    server = Server()
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    remote = {"type": "image_url", "image_url": {"url": "https://example.test/a.jpg"}}
    make_client(server).complete(
        [{"role": "user", "content": [{"type": "text", "text": "look"}, image, remote]}]
    )
    blocks = server.payload["messages"][0]["content"]
    assert blocks[0] == {"type": "text", "text": "look"}
    assert blocks[1] == {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"},
    }
    assert blocks[2] == {
        "type": "image",
        "source": {"type": "url", "url": "https://example.test/a.jpg"},
    }


def tool_conversation():
    return [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "read two files"},
        {
            "role": "assistant",
            "content": "Reading.",
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
                },
                {
                    "id": "toolu_2",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": ""},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "A"},
        {"role": "tool", "tool_call_id": "toolu_2", "content": "B"},
    ]


def test_assistant_tool_calls_and_tool_results_are_translated():
    server = Server()
    make_client(server).complete(tool_conversation())

    messages = server.payload["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    assert messages[1]["content"] == [
        {"type": "text", "text": "Reading."},
        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "a.py"}},
        {"type": "tool_use", "id": "toolu_2", "name": "read_file", "input": {}},
    ]
    assert messages[2]["content"] == [
        {"type": "tool_result", "tool_use_id": "toolu_1", "content": "A"},
        {"type": "tool_result", "tool_use_id": "toolu_2", "content": "B"},
    ]


def test_a_note_after_tool_results_joins_their_user_message_and_loses_its_marker():
    server = Server()
    conversation = tool_conversation() + [note_message("[Self-check] look again")]
    make_client(server).complete(conversation)

    messages = server.payload["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    kinds = [block["type"] for block in messages[2]["content"]]
    assert kinds == ["tool_result", "tool_result", "text"]
    assert "_note" not in json.dumps(server.payload)


def test_tools_are_translated_and_the_last_one_is_a_cache_breakpoint():
    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Read",
                "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
        },
        {"type": "function", "function": {"name": "ping", "description": "Ping"}},
    ]
    plain, cached = Server(), Server()
    make_client(plain).complete([{"role": "user", "content": "hi"}], tools)
    make_client(cached, cache_breakpoints=True).complete([{"role": "user", "content": "hi"}], tools)

    sent = plain.payload["tools"]
    assert sent[0] == {
        "name": "read_file",
        "description": "Read",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }
    assert sent[1]["input_schema"] == {"type": "object", "properties": {}}
    assert all("cache_control" not in tool for tool in sent)
    assert cached.payload["tools"][-1]["cache_control"] == EPHEMERAL
    assert "cache_control" not in cached.payload["tools"][0]


def test_rolling_breakpoint_sits_on_the_last_block_of_the_last_message():
    server = Server()
    make_client(server, cache_breakpoints=True).complete(tool_conversation())

    messages = server.payload["messages"]
    assert messages[-1]["content"][-1]["cache_control"] == EPHEMERAL
    marked = [
        block for message in messages for block in message["content"] if "cache_control" in block
    ]
    assert len(marked) == 1


def test_temperature_is_sent_when_thinking_is_off():
    server = Server()
    make_client(server).complete(
        [{"role": "user", "content": "hi"}], temperature=0.3, max_tokens=900
    )
    assert server.payload["temperature"] == 0.3
    assert server.payload["max_tokens"] == 900
    assert "thinking" not in server.payload


def test_request_options_are_merged_into_the_body():
    server = Server()
    client = make_client(server, extra_body={"top_k": 40}, extra_headers={"anthropic-beta": "x"})
    client.complete([{"role": "user", "content": "hi"}])
    assert server.payload["top_k"] == 40
    assert server.requests[0].headers["anthropic-beta"] == "x"


# ---------------------------------------------------------------- streaming


def test_text_is_streamed_and_usage_counts_cache_tokens():
    events = text_events("Hel", "lo")
    events[0] = message_start(input_tokens=12, cache_creation=100, cache_read=900)
    events[-2]["usage"] = {"output_tokens": 7}
    server = Server(sse(*events))
    seen: List[str] = []

    turn = make_client(server).complete([{"role": "user", "content": "hi"}], on_text=seen.append)

    assert seen == ["Hel", "lo"]
    assert turn.content == "Hello"
    assert turn.finish_reason == "stop"
    assert turn.tool_calls == []
    assert turn.usage["prompt_tokens"] == 12 + 100 + 900
    assert turn.usage["completion_tokens"] == 7
    assert turn.usage["total_tokens"] == 12 + 100 + 900 + 7
    assert turn.usage["cached_tokens"] == 900


def test_usage_has_no_cached_tokens_key_without_cache_reads():
    turn = make_client(Server()).complete([{"role": "user", "content": "hi"}])
    assert "cached_tokens" not in turn.usage


@pytest.mark.parametrize(
    "stop_reason, expected",
    [
        ("end_turn", "stop"),
        ("stop_sequence", "stop"),
        ("max_tokens", "length"),
        ("tool_use", "tool_calls"),
    ],
)
def test_stop_reasons_map_to_openai_finish_reasons(stop_reason, expected):
    server = Server(sse(*text_events("x", stop_reason=stop_reason)))
    turn = make_client(server).complete([{"role": "user", "content": "hi"}])
    assert turn.finish_reason == expected


def test_tool_use_blocks_stream_into_tool_calls():
    server = Server(
        sse(
            message_start(),
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Reading."},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "content_block_start",
                "index": 1,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_9",
                    "name": "read_file",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '{"path": '},
            },
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": '"a.py"}'},
            },
            {"type": "content_block_stop", "index": 1},
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_10",
                    "name": "ping",
                    "input": {},
                },
            },
            {"type": "content_block_stop", "index": 2},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 30},
            },
            {"type": "message_stop"},
        )
    )
    turn = make_client(server).complete([{"role": "user", "content": "go"}])

    assert turn.finish_reason == "tool_calls"
    assert turn.content == "Reading."
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("toolu_9", "read_file", '{"path": "a.py"}'),
        ("toolu_10", "ping", "{}"),
    ]
    assert turn.tool_calls[0].parsed_arguments() == {"path": "a.py"}


def test_ping_events_and_comment_lines_are_ignored():
    body = b': keep-alive\n\nevent: ping\ndata: {"type": "ping"}\n\n' + sse(*text_events("ok"))
    turn = make_client(Server(body)).complete([{"role": "user", "content": "hi"}])
    assert turn.content == "ok"


# ----------------------------------------------------------------- thinking


def thinking_events():
    return [
        message_start(),
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Let me "},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "think."},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "signature_delta", "signature": "sig-abc"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "redacted_thinking", "data": "opaque"},
        },
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {
            "type": "content_block_delta",
            "index": 2,
            "delta": {"type": "text_delta", "text": "Done."},
        },
        {"type": "content_block_stop", "index": 2},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn"},
            "usage": {"output_tokens": 9},
        },
        {"type": "message_stop"},
    ]


def test_high_effort_enables_extended_thinking_without_temperature():
    server = Server(sse(*thinking_events()))
    make_client(server).complete(
        [{"role": "user", "content": "hard"}], effort="high", max_tokens=8192, temperature=0.2
    )
    assert server.payload["thinking"] == {"type": "enabled", "budget_tokens": 4096}
    assert "temperature" not in server.payload


def test_thinking_budget_stays_below_max_tokens_and_within_limits():
    large, small = Server(sse(*thinking_events())), Server()
    make_client(large).complete(
        [{"role": "user", "content": "x"}], effort="high", max_tokens=100000
    )
    make_client(small).complete([{"role": "user", "content": "x"}], effort="high", max_tokens=1024)

    assert large.payload["thinking"]["budget_tokens"] == 16384
    assert "thinking" not in small.payload  # no room for the 1024 minimum budget
    assert "temperature" in small.payload


def test_thinking_false_or_default_leaves_reasoning_off():
    for options in ({"thinking": False}, {}, {"thinking": False, "effort": "high"}):
        server = Server()
        make_client(server).complete([{"role": "user", "content": "x"}], **options)
        expected = "effort" in options and options.get("thinking") is not False
        assert ("thinking" in server.payload) == expected


def test_reasoning_streams_and_signed_blocks_are_kept_on_the_turn():
    server = Server(sse(*thinking_events()))
    reasoning: List[str] = []
    turn = make_client(server).complete(
        [{"role": "user", "content": "hard"}],
        effort="high",
        on_reasoning=reasoning.append,
    )

    assert reasoning == ["Let me ", "think."]
    assert turn.content == "Done."
    assert turn.thinking_blocks == [
        {"type": "thinking", "thinking": "Let me think.", "signature": "sig-abc"},
        {"type": "redacted_thinking", "data": "opaque"},
    ]
    message = turn.to_message_dict()
    assert message["_thinking_blocks"] == turn.thinking_blocks
    assert message["content"] == "Done."


def test_a_plain_turn_adds_no_thinking_key_to_its_message():
    turn = AssistantTurn(content="hi")
    assert "_thinking_blocks" not in turn.to_message_dict()


def test_signed_thinking_blocks_go_back_first_when_thinking_is_on():
    blocks = [{"type": "thinking", "thinking": "hmm", "signature": "s1"}]
    history = [
        {"role": "user", "content": "go"},
        {
            "role": "assistant",
            "content": "Reading.",
            "_thinking_blocks": blocks,
            "tool_calls": [
                {
                    "id": "toolu_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "toolu_1", "content": "A"},
    ]
    on, off = Server(), Server()
    make_client(on).complete(history, effort="high", max_tokens=8192)
    make_client(off).complete(history, max_tokens=8192)

    assert on.payload["messages"][1]["content"][0] == blocks[0]
    assert [b["type"] for b in on.payload["messages"][1]["content"]] == [
        "thinking",
        "text",
        "tool_use",
    ]
    assert [b["type"] for b in off.payload["messages"][1]["content"]] == ["text", "tool_use"]


def test_other_providers_never_see_thinking_blocks():
    message = AssistantTurn(
        content="x", thinking_blocks=[{"type": "thinking", "thinking": "t", "signature": "s"}]
    ).to_message_dict()
    assert all(not key.startswith("_") for m in wire_messages([message]) for key in m)


# ------------------------------------------------------------------- errors


@pytest.mark.parametrize(
    "status, unavailable",
    [
        (400, False),
        (401, False),
        (403, False),
        (404, True),
        (429, True),
        (500, True),
        (503, True),
        (529, True),
    ],
)
def test_http_errors_are_classified_like_the_openai_client(status, unavailable):
    server = Server(error_body("api_error", "nope"), status=status)
    with pytest.raises(LLMError) as info:
        make_client(server).complete([{"role": "user", "content": "hi"}])

    assert info.value.unavailable is unavailable
    assert not info.value.unreachable
    assert f"HTTP {status}" in str(info.value) and "nope" in str(info.value)


def test_unauthorized_names_the_api_key():
    server = Server(error_body("authentication_error", "invalid x-api-key"), status=401)
    with pytest.raises(LLMError, match="check the API key"):
        make_client(server).complete([{"role": "user", "content": "hi"}])


def test_a_too_long_prompt_is_recognized_as_a_context_overflow():
    from joshu.core.llm_client import is_context_overflow

    server = Server(
        error_body("invalid_request_error", "prompt is too long: 250000 tokens"), status=400
    )
    with pytest.raises(LLMError) as info:
        make_client(server).complete([{"role": "user", "content": "hi"}])
    assert is_context_overflow(info.value)


def test_timeouts_and_connection_failures_are_unreachable_and_unavailable():
    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    for handler in (timeout, refused):
        with pytest.raises(LLMError) as info:
            make_client(Server(handler=handler)).complete([{"role": "user", "content": "hi"}])
        assert info.value.unreachable and info.value.unavailable


def test_an_error_event_in_the_stream_is_raised():
    body = sse(
        message_start(),
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
    )
    with pytest.raises(LLMError) as info:
        make_client(Server(body)).complete([{"role": "user", "content": "hi"}])
    assert info.value.unavailable and "Overloaded" in str(info.value)

    bad = sse(
        message_start(),
        {"type": "error", "error": {"type": "invalid_request_error", "message": "bad"}},
    )
    with pytest.raises(LLMError) as info:
        make_client(Server(bad)).complete([{"role": "user", "content": "hi"}])
    assert not info.value.unavailable


def test_an_empty_stream_is_unavailable():
    with pytest.raises(LLMError) as info:
        make_client(Server(b"")).complete([{"role": "user", "content": "hi"}])
    assert info.value.unavailable


def test_transient_errors_are_retried_then_succeed():
    attempts = []

    def handler(request):
        attempts.append(1)
        if len(attempts) == 1:
            return httpx.Response(529, content=error_body("overloaded_error", "busy"))
        return httpx.Response(200, content=sse(*text_events("ok")))

    server = Server(handler=handler)
    turn = make_client(server, max_retries=2).complete([{"role": "user", "content": "hi"}])
    assert turn.content == "ok" and len(attempts) == 2


def test_retries_give_up_and_client_errors_are_not_retried():
    busy = Server(error_body("overloaded_error", "busy"), status=529)
    with pytest.raises(LLMError):
        make_client(busy, max_retries=2).complete([{"role": "user", "content": "hi"}])
    assert len(busy.requests) == 3

    bad = Server(error_body("invalid_request_error", "bad"), status=400)
    with pytest.raises(LLMError):
        make_client(bad, max_retries=2).complete([{"role": "user", "content": "hi"}])
    assert len(bad.requests) == 1


def test_retry_after_is_honored(monkeypatch):
    waits: List[float] = []
    monkeypatch.setattr(anthropic_client, "_sleep", waits.append)
    replies = iter(
        [
            httpx.Response(
                429, headers={"retry-after": "3"}, content=error_body("rate_limit_error", "slow")
            ),
            httpx.Response(200, content=sse(*text_events("ok"))),
        ]
    )
    server = Server(handler=lambda request: next(replies))
    make_client(server, max_retries=1).complete([{"role": "user", "content": "hi"}])
    assert waits == [3.0]


# ------------------------------------------------------------------ routing


def test_the_anthropic_preset_is_native():
    provider = BUILTIN_PROVIDERS["anthropic"]
    assert provider.base_url == "https://api.anthropic.com"
    assert provider.protocol == "anthropic"
    assert provider.cache_control_models == ["*"]
    assert provider.api_key_env == "ANTHROPIC_API_KEY"


def test_custom_providers_may_choose_the_native_protocol_but_only_a_known_one():
    from joshu.core.providers import ProviderError

    custom = get_providers({"proxy": {"base_url": "http://gw/anthropic", "protocol": "anthropic"}})
    assert custom["proxy"].protocol == "anthropic"
    assert get_providers({"x": {"base_url": "http://h/v1"}})["x"].protocol == "openai"
    with pytest.raises(ProviderError, match="protocol"):
        get_providers({"x": {"base_url": "http://h/v1", "protocol": "grpc"}})


def test_create_chat_client_builds_the_native_client_for_anthropic(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-x")
    client = create_chat_client("claude-sonnet-5-5", "anthropic")

    assert isinstance(client, AnthropicChatClient)
    assert client.model == "claude-sonnet-5-5"
    assert client.cache_breakpoints is True
    assert client.base_url == "https://api.anthropic.com"


def test_other_providers_keep_the_openai_client(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    assert isinstance(create_chat_client("gpt-x", "openai"), OpenAIChatClient)
    routed = create_chat_client("anthropic/claude-sonnet-5-5", "openrouter")
    assert isinstance(routed, OpenAIChatClient) and routed.cache_breakpoints


def test_native_and_openai_clients_can_share_a_fallback_chain(monkeypatch):
    from joshu.core.config import get_config_manager

    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    config = get_config_manager()
    config.set("provider", "anthropic")
    config.set("model", "claude-sonnet-5-5")
    config.set("models", {"gpt": {"provider": "openai", "model": "gpt-x"}})
    config.set("fallback_providers", ["gpt"])

    client = create_chat_client()

    assert isinstance(client, FallbackChatClient)
    assert isinstance(client.clients[0], AnthropicChatClient)
    assert isinstance(client.clients[1], OpenAIChatClient)


def test_the_fallback_client_forwards_options_to_the_native_client():
    server = Server()
    client = FallbackChatClient([make_client(server)])
    client.complete([{"role": "user", "content": "x"}], effort="high", max_tokens=8192)
    assert server.payload["thinking"]["type"] == "enabled"


def test_listing_models_uses_the_native_endpoint_and_headers(monkeypatch):
    from joshu.core import model_catalog

    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-list")
    seen = {}

    def fake_get(url, headers=None, timeout=None, params=None):
        seen.update(url=url, headers=headers, params=params)
        return httpx.Response(
            200,
            json={"data": [{"id": "claude-b"}, {"id": "claude-a"}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(model_catalog.httpx, "get", fake_get)
    models = model_catalog.list_models(BUILTIN_PROVIDERS["anthropic"])

    assert [m.id for m in models] == ["claude-a", "claude-b"]
    assert seen["url"] == "https://api.anthropic.com/v1/models"
    assert seen["headers"]["x-api-key"] == "sk-ant-list"
    assert seen["headers"]["anthropic-version"] == "2023-06-01"
    assert "Authorization" not in seen["headers"]


def test_a_full_agent_turn_round_trips_through_the_client(tmp_path):
    """A tool call, its result and the follow-up answer, as the agent loop sends them."""
    from joshu.core.agent import Agent
    from joshu.core.permissions import PermissionManager, PermissionMode
    from joshu.tools import filesystem_tools

    (tmp_path / "notes.txt").write_text("hello notes", encoding="utf-8")
    filesystem_tools.set_workspace_root(tmp_path)
    replies = iter(
        [
            sse(
                message_start(),
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "read_file",
                        "input": {},
                    },
                },
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": '{"path": "notes.txt"}'},
                },
                {"type": "content_block_stop", "index": 0},
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 4},
                },
                {"type": "message_stop"},
            ),
            sse(*text_events("It says hello notes.")),
        ]
    )
    server = Server(handler=lambda request: httpx.Response(200, content=next(replies)))
    try:
        agent = Agent(
            client=make_client(server, cache_breakpoints=True),
            permissions=PermissionManager(PermissionMode.BYPASS),
            cwd=tmp_path,
            persist=False,
        )
        response = agent.run("what does notes.txt say?")
    finally:
        filesystem_tools._workspace_root = None

    assert response.text == "It says hello notes."
    second = json.loads(server.requests[1].content)
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_1"
    assert "hello notes" in result["content"]
    assert second["messages"][-1]["content"][-1]["cache_control"] == EPHEMERAL
