"""Effort levels: the setting, /effort, and how each provider is asked."""

import httpx
import pytest
from test_agent_loop import FakeClient, make_agent, text
from test_anthropic_client import Server, sse, thinking_events

from joshu.core.anthropic_client import AnthropicChatClient, uses_adaptive_thinking
from joshu.core.config import get_config_manager
from joshu.core.openai_responses_client import OpenAIResponsesClient


def anthropic(server, model):
    return AnthropicChatClient(
        "https://api.anthropic.com",
        "sk-ant-test",
        model,
        transport=httpx.MockTransport(server),
        max_retries=0,
    )


@pytest.mark.parametrize(
    "model, adaptive",
    [
        ("claude-opus-5-5", True),
        ("claude-fable-5-2", True),
        ("claude-sonnet-5-5", True),
        ("claude-haiku-5-5", True),
        ("claude-opus-4-7", True),
        ("claude-sonnet-4-6", True),
        ("claude-opus-4-5-20251101", False),
        ("claude-sonnet-4-5", False),
        ("claude-haiku-4-5", False),
    ],
)
def test_which_models_think_adaptively(model, adaptive):
    assert uses_adaptive_thinking(model) is adaptive


def test_adaptive_models_get_output_config_effort_and_no_budget():
    server = Server()
    anthropic(server, "claude-opus-5-5").complete(
        [{"role": "user", "content": "x"}], effort="xhigh", max_tokens=32000
    )

    assert server.payload["output_config"] == {"effort": "xhigh"}
    assert "budget_tokens" not in str(server.payload.get("thinking"))
    assert "temperature" not in server.payload


def test_adaptive_models_are_never_sent_thinking_disabled():
    server = Server()
    anthropic(server, "claude-opus-5-5").complete(
        [{"role": "user", "content": "x"}], thinking=False, max_tokens=4096
    )

    assert server.payload.get("thinking", {}).get("type") != "disabled"
    assert "output_config" not in server.payload


def test_adaptive_models_replay_thinking_blocks():
    server = Server(sse(*thinking_events()))
    client = anthropic(server, "claude-sonnet-5-5")
    turn = client.complete([{"role": "user", "content": "x"}], max_tokens=4096)
    history = [
        {"role": "user", "content": "x"},
        turn.to_message_dict(),
        {"role": "user", "content": "y"},
    ]

    client.complete(history, max_tokens=4096)

    sent = server.payload["messages"][1]["content"]
    assert any(block.get("type") == "thinking" for block in sent)


def test_older_models_get_a_budget_that_grows_with_effort():
    budgets = {}
    for level in ("low", "medium", "high", "xhigh", "max"):
        server = Server(sse(*thinking_events()))
        anthropic(server, "claude-sonnet-4-5").complete(
            [{"role": "user", "content": "x"}], effort=level, max_tokens=128000
        )
        budgets[level] = server.payload["thinking"]["budget_tokens"]

    assert budgets["low"] < budgets["medium"] < budgets["high"] < budgets["xhigh"] < budgets["max"]
    assert "output_config" not in server.payload


def test_opus_4_5_effort_is_capped_at_high():
    server = Server(sse(*thinking_events()))
    anthropic(server, "claude-opus-4-5-20251101").complete(
        [{"role": "user", "content": "x"}], effort="max", max_tokens=64000
    )

    assert server.payload["output_config"] == {"effort": "high"}


def test_responses_api_gets_the_level_mapped():
    class Recorder:
        payload = None

        def __call__(self, request):
            import json

            Recorder.payload = json.loads(request.content)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b'data: {"type": "response.completed", "response": {"output": [], "usage": {}}}\n\n',
            )

    for level, sent in (("low", "low"), ("medium", "medium"), ("xhigh", "high"), ("max", "high")):
        client = OpenAIResponsesClient(
            "https://api.openai.com/v1",
            "sk",
            "gpt-5",
            transport=httpx.MockTransport(Recorder()),
            max_retries=0,
        )
        try:
            client.complete([{"role": "user", "content": "x"}], effort=level)
        except Exception:
            pass
        assert Recorder.payload["reasoning"]["effort"] == sent


def test_openai_compatible_client_maps_the_level_into_its_effort_options():
    from joshu.core.llm_client import OpenAIChatClient, _effort_options

    client = OpenAIChatClient.__new__(OpenAIChatClient)
    client.high_effort_options = {"reasoning": {"effort": "high"}}

    assert _effort_options(client.high_effort_options, "low") == {"reasoning": {"effort": "low"}}
    assert _effort_options(client.high_effort_options, "max") == {"reasoning": {"effort": "high"}}


class Recording(FakeClient):
    def __init__(self, turns):
        super().__init__(turns)
        self.efforts = []

    def complete(self, messages, tools=None, **kwargs):
        self.efforts.append(kwargs.get("effort"))
        return super().complete(messages, tools, **kwargs)


def test_the_effort_setting_is_sent_with_each_call():
    get_config_manager().set("effort", "low")
    client = Recording([text("ok")])

    make_agent(client).run("hello")

    assert client.efforts == ["low"]


def test_think_hard_raises_a_lower_effort_but_never_lowers_one():
    get_config_manager().set("effort", "low")
    client = Recording([text("ok")])
    make_agent(client).run("ultrathink about it")
    assert client.efforts == ["high"]

    get_config_manager().set("effort", "max")
    client = Recording([text("ok")])
    make_agent(client).run("ultrathink about it")
    assert client.efforts == ["max"]


def test_no_setting_sends_no_effort():
    client = Recording([text("ok")])

    make_agent(client).run("hello")

    assert client.efforts == [None]


def test_an_unknown_level_is_refused_by_config():
    assert get_config_manager().set("effort", "extreme") is False


def test_cli_refuses_an_unknown_effort():
    from typer.testing import CliRunner

    from joshu.ui.cli import app

    result = CliRunner().invoke(app, ["run", "--effort", "extreme", "-p", "hi"])

    assert result.exit_code == 2
    assert "Unknown effort" in result.output


def test_auto_clears_the_setting():
    config = get_config_manager()
    config.set("effort", "high")
    assert config.set("effort", "auto")
    assert config.get("effort") == ""
