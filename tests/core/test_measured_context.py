"""Compaction and the context bar go by the prompt size the provider reports."""

from test_agent_loop import FakeClient, make_agent, text, workspace  # noqa: F401

from joshu.core.compaction import SUMMARY_PREFIX, estimate_tokens
from joshu.core.llm_client import AssistantTurn


def reply(content, prompt_tokens):
    return AssistantTurn(
        content=content,
        finish_reason="stop",
        usage={"prompt_tokens": prompt_tokens, "completion_tokens": 5},
    )


def summarized(agent):
    return any(SUMMARY_PREFIX in str(m.get("content") or "") for m in agent.messages)


def test_reported_prompt_size_is_used(workspace):  # noqa: F811
    # Short messages, but the provider says the prompt was 9,000 tokens (tools,
    # system prompt, a tokenizer that counts more): the next request compacts
    client = FakeClient([reply("a1", 9_000), reply("a2", 9_000), text("summary"), reply("a3", 100)])
    agent = make_agent(client, context_window=10_000, compact_threshold=0.8)
    agent.run("first")
    agent.run("second")
    assert estimate_tokens(agent.messages) < 100

    agent.run("third")

    assert summarized(agent)


def test_messages_after_the_measurement_are_estimated(workspace):  # noqa: F811
    client = FakeClient([reply("a1", 500)])
    agent = make_agent(client, context_window=10_000)
    agent.run("hi")
    agent.messages.append({"role": "user", "content": "x" * 4000})

    assert agent.context_tokens() >= 500 + 1000


def test_without_reported_usage_the_estimate_is_used(workspace):  # noqa: F811
    agent = make_agent(FakeClient([text("a1")]), context_window=10_000)
    agent.run("hello")

    assert agent.context_tokens() == estimate_tokens(agent.messages)


def test_a_replaced_history_drops_the_measurement(workspace):  # noqa: F811
    agent = make_agent(FakeClient([reply("a1", 9_000)]), context_window=10_000)
    agent.run("hello")
    assert agent.context_tokens() >= 9_000

    agent.messages = agent.messages[:1]

    assert agent.context_tokens() == estimate_tokens(agent.messages)


def test_small_reported_usage_does_not_compact(workspace):  # noqa: F811
    client = FakeClient([reply("a1", 50), reply("a2", 60), reply("a3", 70)])
    agent = make_agent(client, context_window=10_000, compact_threshold=0.8)
    for prompt in ("one", "two", "three"):
        agent.run(prompt)

    assert not summarized(agent)
