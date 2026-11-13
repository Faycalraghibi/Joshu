"""Agent loop: notes aren't requests, settings apply, failures don't end a request."""

import threading
from types import SimpleNamespace

import pytest
from test_agent_loop import FakeClient, call, make_agent, text, workspace  # noqa: F401

from joshu.core.agent import _tool_failed, looks_cut_off, malformed_reply
from joshu.core.llm_client import AssistantTurn, FallbackChatClient, LLMError

# ------------------------------------------------- notes the harness adds


def test_a_harness_note_is_not_a_request(workspace):  # noqa: F811
    # "Let me check." is sent back with a note; the note isn't a second request
    agent = make_agent(FakeClient([text("Let me check."), text("All good.")]))
    agent.run("is it fine?")

    assert agent.requests() == ["is it fine?"]


def test_rewind_after_a_note_goes_back_before_the_request(workspace):  # noqa: F811
    agent = make_agent(FakeClient([text("Let me check."), text("All good.")]))
    agent.run("is it fine?")

    agent.rewind(1)

    assert [m["role"] for m in agent.messages] == ["system"]


def test_notes_are_not_sent_with_private_keys(workspace):  # noqa: F811
    client = FakeClient([text("Let me check."), text("All good.")])
    agent = make_agent(client)
    agent.run("is it fine?")

    from joshu.core.llm_client import wire_messages

    assert all(not k.startswith("_") for m in wire_messages(agent.messages) for k in m)


# ------------------------------------------------------------------ settings


def test_temperature_setting_is_used(monkeypatch):
    from joshu.core.config import get_config_manager

    get_config_manager().set("temperature", 0.7)
    try:
        agent = make_agent(FakeClient([]))
        assert agent.temperature == 0.7
    finally:
        get_config_manager().set("temperature", None)


# -------------------------------------------------------- broken-reply checks


def test_tool_markup_in_a_code_block_is_an_answer():
    reply = (
        'The format is:\n```xml\n<tool_call>{"name": "read_file"}</tool_call>\n```\nThat is all.'
    )
    assert malformed_reply(reply, False, False) is None


def test_an_explanation_ending_with_i_will_is_an_answer():
    reply = (
        "The config is read once at startup, so changes need a restart. "
        "I will note that the cache is per process."
    )
    assert malformed_reply(reply, False, False) is None


@pytest.mark.parametrize("reply", ["Let me look at the tests.", "I'll check the config:"])
def test_an_announced_step_is_still_sent_back(reply):
    assert malformed_reply(reply, False, False) is not None


@pytest.mark.parametrize("reply", ["That didn't work :(", "Call it as `run(` then args."])
def test_text_that_only_looks_unclosed_is_not_cut_off(reply):
    assert not looks_cut_off(reply)


def test_output_starting_with_the_word_error_is_not_a_failure():
    assert not _tool_failed("Error handling was added to app.py")
    assert _tool_failed("Error: file not found")


# ---------------------------------------------------------------------- reset


def test_reset_forgets_the_old_conversations_state(workspace):  # noqa: F811
    agent = make_agent(FakeClient([]))
    agent.background_tasks["t1"] = SimpleNamespace()
    agent.trace.append({"kind": "model"})
    agent._loaded_tools.add("code_nav")
    agent._verify_off = True

    agent.reset()

    assert agent.background_tasks == {}
    assert agent.trace == []
    assert agent._loaded_tools == set()
    assert agent._verify_off is False
    assert agent.team is None


# ---------------------------------------------------------------- compaction


class SummaryFails(FakeClient):
    def complete(self, messages, tools=None, **kwargs):
        if messages and "summar" in str(messages[0].get("content", "")).lower():
            raise LLMError("summary failed")
        return super().complete(messages, tools, **kwargs)


def test_a_failed_summary_does_not_end_the_request(workspace):  # noqa: F811
    agent = make_agent(SummaryFails([text("done")]), context_window=50, compact_threshold=0.1)
    agent.messages += [
        {"role": "user", "content": "old request " * 50},
        {"role": "assistant", "content": "old answer " * 50},
    ]

    assert agent.run("new request").text == "done"


class Overflows(FakeClient):
    def __init__(self, turns):
        super().__init__(turns)
        self.overflowed = False

    def complete(self, messages, tools=None, **kwargs):
        if tools is not None and not self.overflowed:
            self.overflowed = True
            raise LLMError("HTTP 400: This model's maximum context length is 8192 tokens")
        if tools is None:  # the summary
            return AssistantTurn(
                content="summary", usage={"prompt_tokens": 100, "completion_tokens": 20}
            )
        return super().complete(messages, tools, **kwargs)


def test_context_overflow_compacts_and_retries(workspace):  # noqa: F811
    client = Overflows([text("done")])
    agent = make_agent(client)
    agent.messages += [
        {"role": "user", "content": "old request"},
        {"role": "assistant", "content": "old answer"},
        {"role": "user", "content": "older request"},
        {"role": "assistant", "content": "older answer"},
    ]

    assert agent.run("new request").text == "done"
    assert client.overflowed


def test_summary_tokens_count_toward_usage(workspace):  # noqa: F811
    client = Overflows([text("done")])
    agent = make_agent(client)
    agent.messages += [
        {"role": "user", "content": "a"},
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "c"},
        {"role": "assistant", "content": "d"},
    ]
    agent.run("new request")

    assert agent.usage["prompt_tokens"] >= 100


def test_compaction_disables_thinking():
    from joshu.core.compaction import compact_messages

    seen_kwargs = []

    class RecordingClient:
        model = "fake"

        def complete(self, messages, tools=None, **kwargs):
            seen_kwargs.append(kwargs)
            return AssistantTurn(content="compact summary")

    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "turn 1"},
        {"role": "assistant", "content": "ans 1"},
        {"role": "user", "content": "turn 2"},
        {"role": "assistant", "content": "ans 2"},
        {"role": "user", "content": "turn 3"},
    ]
    compact_messages(messages, RecordingClient(), keep_recent=1)
    assert seen_kwargs and seen_kwargs[0].get("thinking") is False


def test_overflow_recovery_skips_summarize_when_clearing_is_enough(workspace, monkeypatch):  # noqa: F811
    agent = make_agent(FakeClient([]), context_window=20000, compact_threshold=0.8)
    # Build >10 old tool results with big output (>5000 tokens freed)
    for i in range(10):
        cid = f"c{i}"
        agent.messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": cid,
                        "type": "function",
                        "function": {"name": "read_file", "arguments": f'{{"path": "f{i}.py"}}'},
                    }
                ],
            }
        )
        agent.messages.append({"role": "tool", "tool_call_id": cid, "content": "x" * 10000})

    called_summarize = []
    monkeypatch.setattr(agent, "_summarize", lambda tokens: called_summarize.append(tokens) or True)

    assert agent._compact_after_overflow() is True
    assert called_summarize == []


def test_request_tools_is_cached_and_invalidates_on_changes(workspace, monkeypatch):  # noqa: F811
    from joshu.core import tool_schema
    from joshu.core.permissions import PermissionMode

    agent = make_agent(FakeClient([]))
    calls = 0
    real_lean = tool_schema.lean_definition

    def counting_lean(defn):
        nonlocal calls
        calls += 1
        return real_lean(defn)

    monkeypatch.setattr(tool_schema, "lean_definition", counting_lean)
    first = agent.request_tools()
    first_calls = calls
    assert first_calls > 0

    second = agent.request_tools()
    assert second == first
    assert calls == first_calls  # served from cache

    agent._loaded_tools.add("web_fetch")
    agent.request_tools()
    assert calls > first_calls  # invalidated when loaded tools change

    after_load_calls = calls
    agent.set_mode(PermissionMode.PLAN)
    agent.request_tools()
    assert calls > after_load_calls  # invalidated when permission mode changes


# ------------------------------------------------------------ fallback client


class StreamsThenFails:
    model = "first"

    def complete(self, messages, tools=None, *, on_text=None, **kwargs):
        if on_text:
            on_text("Half an ans")
        raise LLMError("server error", unavailable=True)


class Answers:
    model = "second"

    def complete(self, messages, tools=None, *, on_text=None, **kwargs):
        if on_text:
            on_text("A whole answer")
        return AssistantTurn(content="A whole answer")


def test_fallback_does_not_retry_after_text_was_shown():
    shown = []
    client = FallbackChatClient([StreamsThenFails(), Answers()])

    with pytest.raises(LLMError):
        client.complete([{"role": "user", "content": "hi"}], on_text=shown.append)

    assert shown == ["Half an ans"]


# ------------------------------------------------------------ A2A approvals


def test_a2a_approval_gives_up_after_the_timeout(monkeypatch):
    from joshu.a2a import agent_runner
    from joshu.core.permissions import ApprovalChoice, ApprovalRequest

    monkeypatch.setattr(agent_runner, "APPROVAL_TIMEOUT", 0.2)
    runner = agent_runner.AgentTaskRunner.__new__(agent_runner.AgentTaskRunner)
    runner.cancelled = threading.Event()
    runner._pending = {}
    runner._emit = lambda event: None

    choice = runner._approve(ApprovalRequest("run_shell_command", {"command": "ls"}, "", None))

    assert choice == ApprovalChoice.NO
    assert runner._pending == {}


# --------------------------------------------------------------- config files


def test_single_config_file_is_read_and_written_as_utf8(tmp_path):
    from joshu.core.config import ConfigManager

    path = tmp_path / "config.yaml"
    path.write_bytes("model: café-模型\n".encode("utf-8"))
    manager = ConfigManager(str(path))
    manager.layered = False
    assert manager._load_single_file()
    assert manager.config.model == "café-模型"

    manager.save_config()
    assert "café-模型" in path.read_bytes().decode("utf-8")
