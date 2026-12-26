"""Regression tests for Phase 7 UI/TUI fixes, stream_view extraction, and public Agent helpers."""

from __future__ import annotations

import ctypes
import io
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from joshu.core.agent import Agent
from joshu.core.ask import Question
from joshu.core.llm_client import AssistantTurn
from joshu.core.permissions import ApprovalChoice, PermissionManager, PermissionMode
from joshu.core.sessions import load_session
from joshu.ui import (
    agent_factory,
    agent_ui,
    approvals,
    cli_run,
    cli_skills,
    display,
    key_listener,
    stream_view,
)
from joshu.ui.cli_handlers import search_handler
from joshu.ui.interactive import command_registry, commands_config

pytest.importorskip("prompt_toolkit")

from prompt_toolkit.application import create_app_session  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402

from joshu.ui.interactive import tui as tui_module  # noqa: E402
from joshu.ui.interactive.interactive_mode import InteractiveMode  # noqa: E402
from joshu.ui.interactive.tui import ResponsiveTUI, run_in_terminal_if_tui  # noqa: E402


def _make_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> InteractiveMode:
    monkeypatch.chdir(tmp_path)
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("test-model", sandbox=False, verbose=False)
    mode.config_manager.save_config = MagicMock()
    mode._start_background_work = MagicMock()
    return mode


# ------------------------------------ 1. approvals.py under ResponsiveTUI


def test_run_in_terminal_if_tui_routes_when_active(monkeypatch):
    calls: list[str] = []

    class _FakeTUI:
        def run_in_terminal(self, fn):
            calls.append("tui")
            return fn()

    monkeypatch.setattr(tui_module, "_active_tui", None)
    assert run_in_terminal_if_tui(lambda: "direct") == "direct"
    assert calls == []

    monkeypatch.setattr(tui_module, "_active_tui", _FakeTUI())
    assert run_in_terminal_if_tui(lambda: "via-tui") == "via-tui"
    assert calls == ["tui"]


def test_approvals_blocking_inputs_route_through_tui_run_in_terminal(monkeypatch):
    calls: list[str] = []

    class _FakeTUI:
        def run_in_terminal(self, fn):
            calls.append("run_in_terminal")
            return fn()

    monkeypatch.setattr(tui_module, "_active_tui", _FakeTUI())
    monkeypatch.setattr(agent_ui, "can_show_menu", lambda: False, raising=False)

    options = [(ApprovalChoice.YES, "Yes"), (ApprovalChoice.NO, "No")]
    with patch("builtins.input", return_value="1"), patch("builtins.print"):
        assert approvals._choose("Allow?", options) == ApprovalChoice.YES
    assert len(calls) == 1

    question = Question("Pick?", [("Alpha", ""), ("Beta", "")])
    with patch("builtins.input", return_value="2"), patch("builtins.print"):
        assert approvals._ask_typed(question, [("Alpha", "Alpha"), ("Beta", "Beta")]) == ["Beta"]
    assert len(calls) == 2

    # _ask_one OTHER branch routes typed custom answer through run_in_terminal
    monkeypatch.setattr(agent_ui, "can_show_menu", lambda: True, raising=False)
    monkeypatch.setattr(
        agent_ui, "menu", lambda prompt, opts, cancel=None: approvals.OTHER, raising=False
    )
    with patch("builtins.input", return_value="custom text"):
        assert approvals._ask_one(question) == "custom text"
    assert len(calls) == 3

    with patch("builtins.input", return_value="use pytest instead"):
        assert approvals._ask_feedback() == "use pytest instead"
    assert len(calls) == 4


# ------------------------ 2. queued_messages_fn / input_hint_fn end-to-end


def test_queued_messages_and_input_hint_wired_end_to_end_without_monkeypatching(
    tmp_path, monkeypatch
):
    mode = _make_mode(tmp_path, monkeypatch)

    class _FakeClient:
        model = "fake-model"

        def complete(self, messages, tools=None, **kwargs):
            return AssistantTurn(content="ok")

    sentinel_queued = lambda: ["sentinel-q"]  # noqa: E731
    sentinel_hint = lambda: "sentinel-hint"  # noqa: E731
    monkeypatch.setattr(agent_ui, "queued_messages", sentinel_queued)
    monkeypatch.setattr(agent_ui, "input_hint", sentinel_hint)

    with (
        patch("joshu.core.agent.create_chat_client", return_value=_FakeClient()),
        patch("joshu.mcp.startup.load_mcp_tools", return_value=0),
        patch.object(agent_ui, "_start_ide_integration", return_value=None),
    ):
        assert mode._ensure_agent() is True

    assert mode.agent_ui is not None
    assert mode.agent_ui.queued_messages_fn is not None
    assert mode.agent_ui.input_hint_fn == mode._mode_hint

    mode.queued.append("queued follow-up")
    mode.interaction_mode = "plan"
    assert mode.agent_ui.queued_messages_fn() == ["queued follow-up"]
    assert "plan" in mode.agent_ui.input_hint_fn().lower()

    # Running through _run_agent never touches module-level globals
    observed_globals = {}

    def fake_run(prompt, images=None):
        observed_globals["queued"] = agent_ui.queued_messages
        observed_globals["hint"] = agent_ui.input_hint
        return SimpleNamespace(text="done", metadata={})

    mode.agent.run = fake_run  # type: ignore[method-assign]
    with patch("joshu.ui.key_listener.KeyListener"):
        assert mode._run_agent("do work") is True

    assert observed_globals["queued"] is sentinel_queued
    assert observed_globals["hint"] is sentinel_hint
    assert agent_ui.queued_messages is sentinel_queued
    assert agent_ui.input_hint is sentinel_hint


def test_create_console_agent_forwards_callbacks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class _FakeClient:
        model = "fake-model"

        def complete(self, messages, tools=None, **kwargs):
            return AssistantTurn(content="ok")

    q_fn = lambda: ["msg-a"]  # noqa: E731
    h_fn = lambda: "mode-x"  # noqa: E731

    with (
        patch("joshu.core.agent.create_chat_client", return_value=_FakeClient()),
        patch("joshu.mcp.startup.load_mcp_tools", return_value=0),
        patch.object(agent_ui, "_start_ide_integration", return_value=None),
    ):
        _agent, ui = agent_factory.create_console_agent(
            interactive=False,
            quiet=False,
            console=Console(file=io.StringIO(), force_terminal=True, width=100, color_system=None),
            wait_for_mcp=False,
            queued_messages_fn=q_fn,
            input_hint_fn=h_fn,
        )

    assert ui.queued_messages_fn is q_fn
    assert ui.input_hint_fn is h_fn


# ------------------------------ 3. Ctrl+G, _interrupt_thread, console restore


def test_ctrl_g_binding_does_not_double_wrap_in_terminal(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    bound = {
        tuple(str(getattr(k, "value", k)) for k in b.keys): b for b in tui.key_bindings.bindings
    }
    assert ("c-g",) in bound

    with patch.object(tui_module, "open_editor_action") as mock_open:
        bound[("c-g",)].handler(SimpleNamespace())

    mock_open.assert_called_once()
    assert mock_open.call_args.args == (tui.input_buffer,)
    assert "in_terminal_runner" not in mock_open.call_args.kwargs


def test_interrupt_thread_rolls_back_when_set_async_exc_returns_gt_1(monkeypatch):
    calls: list[tuple[int, object]] = []

    def fake_set_async_exc(tid, exc):
        calls.append((tid.value, exc))
        return 2 if exc is not None else 1

    fake_thread = SimpleNamespace(is_alive=lambda: True, ident=12345)
    monkeypatch.setattr(ctypes.pythonapi, "PyThreadState_SetAsyncExc", fake_set_async_exc)

    tui_module._interrupt_thread(fake_thread)  # type: ignore[arg-type]

    assert len(calls) == 2
    assert calls[0][0] == 12345 and calls[0][1] is not None
    assert calls[1] == (12345, None)


def test_interrupt_thread_no_rollback_when_set_async_exc_returns_1(monkeypatch):
    calls: list[tuple[int, object]] = []

    def fake_set_async_exc(tid, exc):
        calls.append((tid.value, exc))
        return 1

    fake_thread = SimpleNamespace(is_alive=lambda: True, ident=67890)
    monkeypatch.setattr(ctypes.pythonapi, "PyThreadState_SetAsyncExc", fake_set_async_exc)

    tui_module._interrupt_thread(fake_thread)  # type: ignore[arg-type]

    assert len(calls) == 1
    assert calls[0][0] == 67890


def test_responsive_tui_run_restores_agent_ui_console_in_finally(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    original_agent_console = Console(file=io.StringIO(), width=80, color_system=None)
    ui = agent_ui.ConsoleAgentUI(original_agent_console)
    mode.agent_ui = ui

    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    observed_during_run: list[Console] = []

    with create_pipe_input() as pipe:

        def run_tui():
            with create_app_session(input=pipe, output=DummyOutput()):
                tui.run()

        thread = threading.Thread(target=run_tui, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 3.0
            while (tui._app is None or not tui._app.is_running) and time.monotonic() < deadline:
                time.sleep(0.02)
            observed_during_run.append(ui.console)
        finally:
            pipe.send_text("\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert observed_during_run and observed_during_run[0] is not original_agent_console
    assert ui.console is original_agent_console
    assert ui._external_live is None


# ----------------------------- 4. stream_view.py extraction & re-exports


def test_stream_view_extraction_reexports_and_monkeypatch_forwarding(monkeypatch):
    for symbol in (
        "QUEUED_SHOWN",
        "queued_messages",
        "input_hint",
        "input_box",
        "_Working",
        "_Trimmed",
        "_StreamView",
        "terminal_safe",
        "_elapsed",
        "_has_open_code_fence",
        "split_complete_blocks",
    ):
        assert getattr(agent_ui, symbol) is getattr(stream_view, symbol)

    # agent_ui.py stays well under 1,000 LOC after extracting stream_view.py
    agent_ui_lines = Path(agent_ui.__file__).read_text(encoding="utf-8").splitlines()
    assert len(agent_ui_lines) < 1000

    # Direct _Working and input_box in stream_view honor monkeypatches on agent_ui
    listener = key_listener.KeyListener()
    listener._thread = MagicMock()
    monkeypatch.setattr(agent_ui, "queued_messages", lambda: ["patched-q"])
    monkeypatch.setattr(agent_ui, "input_hint", lambda: "patched-hint")

    working = stream_view._Working("Thinking")
    buf = io.StringIO()
    con = Console(file=buf, width=100, color_system=None)
    with patch.object(key_listener, "_active", listener):
        con.print(working)
    rendered = buf.getvalue()
    assert "patched-q" in rendered
    assert "patched-hint" in rendered


# ----------------- 5. display.get_console / err_console / search_handler


def test_command_registry_delegates_to_display_get_console(monkeypatch):
    custom = Console(file=io.StringIO(), width=80, color_system=None)
    monkeypatch.setattr(display, "get_console", lambda: custom)
    assert command_registry.get_console() is custom


def test_cli_run_uses_display_err_console_and_has_no_raw_stderr_console():
    source = Path(cli_run.__file__).read_text(encoding="utf-8")
    assert "Console(stderr=True)" not in source
    assert "def _error_console" not in source


def test_search_handler_console_arg_and_tui_routing_without_mutating_module(monkeypatch):
    buf = io.StringIO()
    explicit = Console(file=buf, width=100, color_system=None)
    original_console = search_handler.console

    with (
        patch.object(search_handler, "DDGS_AVAILABLE", True),
        patch.object(
            search_handler,
            "search_web",
            return_value={
                "success": True,
                "results": [{"title": "Alpha", "url": "https://a.test", "snippet": "Body"}],
            },
        ),
    ):
        search_handler.handle_search_command("alpha", console=explicit)

    assert "Alpha" in buf.getvalue()
    assert search_handler.console is original_console


# --------------------- 6. Public Agent helpers & SkillCommands unification


def test_agent_public_save_display_path_and_add_note(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))

    class _FakeClient:
        model = "fake-model"

        def complete(self, messages, tools=None, **kwargs):
            return AssistantTurn(content="hello")

    agent = Agent(
        client=_FakeClient(),
        permissions=PermissionManager(PermissionMode.DEFAULT),
        cwd=tmp_path,
        persist=True,
    )
    agent.run("initial")
    agent.title = "Custom Title"
    agent.save()
    assert load_session(agent.session_id)["title"] == "Custom Title"

    nested = tmp_path / "sub" / "file.py"
    assert agent.display_path(nested) == Path("sub") / "file.py"

    agent.add_note("[Note: extra context]")
    assert "[Note: extra context]" in agent._pending_notes


def test_skill_commands_unified_between_cli_and_slash(tmp_path, monkeypatch):
    assert cli_skills.pick_skills is commands_config._pick_skills
    assert "_pick_skills" not in Path(cli_skills.__file__).read_text(encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    skill_dir = tmp_path / ".agents" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill\n---\nInstructions", encoding="utf-8"
    )

    cli_lines: list[str] = []
    slash_lines: list[str] = []
    cli_skills.SkillCommands(cli_lines.append, slash_style=False).list()
    cli_skills.SkillCommands(slash_lines.append, slash_style=True).list()
    assert any("demo" in line for line in cli_lines)
    assert any("/demo" in line for line in slash_lines)
