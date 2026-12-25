"""Regression tests for Phase 4 agent_ui decomposition and display console helpers."""

from __future__ import annotations

import io
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from joshu.core.ask import Question
from joshu.core.llm_client import AssistantTurn, LLMError
from joshu.core.permissions import ApprovalChoice, ApprovalRequest
from joshu.ui import (
    agent_factory,
    agent_ui,
    approvals,
    diff_render,
    display,
    key_listener,
)
from joshu.ui.agent_ui import ConsoleAgentUI

# ----------------------------------------------------------- display helpers


def test_display_get_console_tracks_console_swap(monkeypatch):
    assert display.get_console() is display.console

    swapped = Console(file=io.StringIO(), width=80, color_system=None)
    monkeypatch.setattr(display, "console", swapped)
    assert display.get_console() is swapped


def test_display_err_console_writes_to_stderr(capsys):
    err = display.err_console()
    assert isinstance(err, Console)
    assert err.stderr is True
    err.print("stderr-check", markup=False)
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stderr-check" in captured.err


# ---------------------------------------------- extracted module public APIs


def test_diff_render_exports_and_reexports():
    assert diff_render.MAX_DIFF_LINES == 24
    assert diff_render.MAX_EXPANDED_DIFF_LINES == 400
    assert agent_ui.MAX_DIFF_LINES == diff_render.MAX_DIFF_LINES
    assert agent_ui.MAX_EXPANDED_DIFF_LINES == diff_render.MAX_EXPANDED_DIFF_LINES
    assert agent_ui.Diff is diff_render.Diff
    assert agent_ui.render_diff is diff_render.render_diff
    assert agent_ui.new_file_diff is diff_render.new_file_diff
    assert agent_ui._diff_stats is diff_render._diff_stats
    assert agent_ui._diff_length is diff_render._diff_length
    assert agent_ui._file_link is diff_render._file_link
    assert agent_ui._relative is diff_render._relative

    diff_text = diff_render.new_file_diff("a = 1\nb = 2\n")
    assert diff_render._diff_stats(diff_text) == (2, 0, 2)
    assert diff_render._diff_length(diff_text) == 2


def test_approvals_exports_and_reexports():
    assert agent_ui.OTHER is approvals.OTHER
    assert agent_ui._always_scope is approvals._always_scope
    assert agent_ui._choose is approvals._choose
    assert agent_ui._ask_one is approvals._ask_one
    assert agent_ui._option_label is approvals._option_label
    assert agent_ui._ask_typed is approvals._ask_typed
    assert agent_ui._ask_feedback is approvals._ask_feedback


def test_agent_factory_exports_and_reexports():
    assert agent_ui.create_console_agent is agent_factory.create_console_agent
    assert agent_ui._start_ide_integration is agent_factory._start_ide_integration


def test_agent_ui_preserves_core_symbols():
    for symbol in (
        "create_console_agent",
        "current_theme",
        "split_complete_blocks",
        "Markdown",
        "Diff",
        "render_diff",
        "new_file_diff",
        "_diff_stats",
        "MAX_EXPANDED_DIFF_LINES",
        "queued_messages",
        "input_hint",
        "ConsoleAgentUI",
        "_StreamView",
        "_Working",
    ):
        assert hasattr(agent_ui, symbol), f"Missing expected symbol on agent_ui: {symbol}"


# ------------------------------------------- monkeypatch propagation checks


def test_render_diff_honors_agent_ui_current_theme_single_lookup(monkeypatch):
    calls = 0
    real_theme = agent_ui.current_theme

    def counting_theme():
        nonlocal calls
        calls += 1
        return real_theme()

    monkeypatch.setattr(agent_ui, "current_theme", counting_theme)

    diff = "@@ -1,10 +1,10 @@\n" + "\n".join(f"+line_{i}" for i in range(10))
    diff_render.render_diff(diff, 10)
    assert calls == 1

    agent_ui.render_diff(diff, 10)
    assert calls == 2


def test_approvals_choose_honors_agent_ui_menu_and_can_show_menu_patches(monkeypatch):
    options = [(ApprovalChoice.YES, "Yes"), (ApprovalChoice.NO, "No")]

    seen = []

    def fake_menu(question, opts, cancel=None):
        seen.append((question, len(opts), cancel))
        return ApprovalChoice.YES

    monkeypatch.setattr(agent_ui, "menu", fake_menu, raising=False)
    assert approvals._choose("Allow?", options) == ApprovalChoice.YES
    assert seen == [("Allow?", 2, ApprovalChoice.NO)]

    # Disabling menu via agent_ui.can_show_menu falls back to typed input
    monkeypatch.setattr(agent_ui, "can_show_menu", lambda: False, raising=False)
    with patch("builtins.input", return_value="2"), patch("builtins.print"):
        assert approvals._choose("Allow?", options) == ApprovalChoice.NO


def test_approvals_ask_one_honors_agent_ui_menu_and_ask_typed_patches(monkeypatch):
    question = Question("Pick one?", [("Alpha", "first"), ("Beta", "second")])

    monkeypatch.setattr(agent_ui, "menu", lambda prompt, opts, cancel=None: "Alpha", raising=False)
    assert approvals._ask_one(question) == ["Alpha"]

    # When can_show_menu returns False on agent_ui, _ask_one delegates to agent_ui._ask_typed
    monkeypatch.setattr(agent_ui, "can_show_menu", lambda: False, raising=False)
    typed_calls = []

    def fake_ask_typed(q, opts):
        typed_calls.append(q.question)
        return ["Beta"]

    monkeypatch.setattr(agent_ui, "_ask_typed", fake_ask_typed)
    assert approvals._ask_one(question) == ["Beta"]
    assert typed_calls == ["Pick one?"]


def test_console_agent_ui_approve_honors_agent_ui_patches():
    console = Console(file=io.StringIO(), force_terminal=True, width=100, color_system=None)
    ui = ConsoleAgentUI(console)
    req = ApprovalRequest("run_shell_command", {"command": "echo hi"}, "echo hi")

    with (
        patch.object(agent_ui, "_choose", return_value=ApprovalChoice.NO) as mock_choose,
        patch.object(agent_ui, "_ask_feedback", return_value="skip it") as mock_feedback,
    ):
        choice = ui.approve(req)

    assert choice == ApprovalChoice.NO
    assert req.feedback == "skip it"
    mock_choose.assert_called_once()
    mock_feedback.assert_called_once()


def test_agent_factory_validates_client_before_mcp_and_honors_wait_for_mcp(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    with (
        patch("joshu.core.agent.create_chat_client", side_effect=LLMError("invalid key")),
        patch("joshu.mcp.startup.load_mcp_tools") as mock_mcp,
    ):
        with pytest.raises(LLMError, match="invalid key"):
            agent_factory.create_console_agent(model="m", provider="openai", quiet=True)
    mock_mcp.assert_not_called()

    class _FakeClient:
        model = "fake-model"

        def complete(self, messages, tools=None, **kwargs):
            return AssistantTurn(content="ok")

    rec_console = Console(record=True)
    mcp_calls = []

    def fake_load_mcp(report=None, **kwargs):
        mcp_calls.append((report, kwargs))
        return 0

    with (
        patch("joshu.core.agent.create_chat_client", return_value=_FakeClient()),
        patch("joshu.mcp.startup.load_mcp_tools", side_effect=fake_load_mcp),
        patch.object(agent_ui, "_start_ide_integration", return_value=None) as ide_patch,
    ):
        agent, ui = agent_factory.create_console_agent(
            interactive=True,
            quiet=False,
            console=rec_console,
            wait_for_mcp=False,
        )

    assert agent is not None
    assert isinstance(ui, ConsoleAgentUI)
    assert mcp_calls == [(None, {"wait": False})]
    assert "[MCP]" not in rec_console.export_text()
    ide_patch.assert_called_once()


# ----------------------------------------- ConsoleAgentUI instance callbacks


def test_console_agent_ui_instance_callbacks_override_module_globals_and_fallback(monkeypatch):
    listener = key_listener.KeyListener()
    listener._thread = MagicMock()

    monkeypatch.setattr(agent_ui, "queued_messages", lambda: ["global-queued"])
    monkeypatch.setattr(agent_ui, "input_hint", lambda: "global hint")

    def render_working(ui: ConsoleAgentUI) -> str:
        ui.set_external_live(lambda: None)
        ui._start_spinner("Thinking")
        assert ui._working is not None
        buf = io.StringIO()
        render_console = Console(file=buf, width=100, color_system=None)
        with patch.object(key_listener, "_active", listener):
            render_console.print(ui._working)
        ui._stop_spinner()
        return buf.getvalue()

    # Default (None) falls back to module-level queued_messages / input_hint
    fallback_ui = ConsoleAgentUI(
        Console(file=io.StringIO(), force_terminal=True, width=100, color_system=None)
    )
    fallback_out = render_working(fallback_ui)
    assert "1 queued" in fallback_out
    assert "global-queued" in fallback_out
    assert "global hint" in fallback_out

    # Instance callbacks override module globals without mutating them
    custom_queue = ["instance-msg-1", "instance-msg-2"]
    custom_ui = ConsoleAgentUI(
        Console(file=io.StringIO(), force_terminal=True, width=100, color_system=None),
        queued_messages_fn=lambda: list(custom_queue),
        input_hint_fn=lambda: "custom accept edits",
    )
    custom_out = render_working(custom_ui)
    assert "2 queued" in custom_out
    assert "instance-msg-1" in custom_out
    assert "custom accept edits" in custom_out
    assert "global-queued" not in custom_out
    assert "global hint" not in custom_out

    # Module globals remain untouched and fallback UI still reads them
    assert agent_ui.queued_messages() == ["global-queued"]
    assert agent_ui.input_hint() == "global hint"
    assert "global-queued" in render_working(fallback_ui)

    # Assigning callbacks after construction also takes effect
    fallback_ui.queued_messages_fn = lambda: ["late-bound"]
    fallback_ui.input_hint_fn = lambda: "late hint"
    late_out = render_working(fallback_ui)
    assert "late-bound" in late_out
    assert "late hint" in late_out
