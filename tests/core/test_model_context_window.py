"""The context window comes from the model when nobody configured one."""

import pytest
from test_agent_loop import FakeClient, make_agent

from joshu.core.config import get_config_manager
from joshu.core.model_catalog import known_context_window


@pytest.mark.parametrize(
    "model, window",
    [
        ("claude-opus-5-5", 1_000_000),
        ("claude-fable-5-2", 1_000_000),
        ("claude-sonnet-5-5", 1_000_000),
        ("claude-haiku-5-5", 1_000_000),
        ("claude-sonnet-4-6", 1_000_000),
        ("anthropic/claude-opus-4.7", 1_000_000),
        ("anthropic.claude-sonnet-5-5", 1_000_000),
        ("claude-opus-4-5", 200_000),
        ("claude-haiku-4-5", 200_000),
        ("claude-3-5-sonnet-20241022", 200_000),
        ("gpt-4.1", 1_047_576),
        ("openai/gpt-4o-mini", 128_000),
        ("gpt-5", 400_000),
        ("google/gemini-2.5-pro", 1_048_576),
        ("my-local-model", None),
        ("", None),
    ],
)
def test_known_windows(model, window):
    assert known_context_window(model) == window


class Client(FakeClient):
    def __init__(self, model):
        super().__init__([])
        self.model = model


def test_agent_uses_the_models_window_when_none_is_configured():
    agent = make_agent(Client("claude-opus-5-5"))

    assert agent.context_window == 1_000_000


def test_a_configured_window_wins():
    get_config_manager().set("context_window", 64000)

    agent = make_agent(Client("claude-opus-5-5"))

    assert agent.context_window == 64000


def test_unknown_models_keep_the_default():
    agent = make_agent(Client("my-local-model"))

    assert agent.context_window == 128000
