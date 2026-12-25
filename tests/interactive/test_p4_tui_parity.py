"""Regression tests for Phase 4 ResponsiveTUI vs Simple REPL parity and hygiene."""

from __future__ import annotations

import io
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("prompt_toolkit")

from prompt_toolkit.application import create_app_session  # noqa: E402
from prompt_toolkit.data_structures import Size  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402
from prompt_toolkit.output.vt100 import Vt100_Output  # noqa: E402
from rich.console import Console  # noqa: E402

from joshu.ui import agent_ui as agent_ui_module  # noqa: E402
from joshu.ui import display  # noqa: E402
from joshu.ui.interactive import (  # noqa: E402
    actions,
    command_registry,
    commands,
    commands_config,
    commands_runtime,
    commands_session,
    keybindings,
)
from joshu.ui.interactive import tui as tui_module  # noqa: E402
from joshu.ui.interactive.interactive_mode import InteractiveMode  # noqa: E402
from joshu.ui.interactive.loop import Loop  # noqa: E402
from joshu.ui.interactive.tui import ResponsiveTUI  # noqa: E402


def _make_mode(tmp_path, monkeypatch) -> InteractiveMode:
    monkeypatch.chdir(tmp_path)
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("test-model", sandbox=False, verbose=False)
    mode.config_manager.save_config = MagicMock()
    mode._start_background_work = MagicMock()
    return mode


# ------------------------------------------------------ 1. Shared actions.py


def test_shared_actions_handlers_cover_all_keybinding_behaviors():
    invalidated = []
    submitted = []
    cleared = []
    bg_called = []

    ui = SimpleNamespace(
        toggle_verbose=MagicMock(),
        show_expanded=MagicMock(),
    )
    agent = SimpleNamespace(requests=lambda: ["first request"])
    mode = SimpleNamespace(
        notice="old notice",
        cycle_mode=MagicMock(return_value="accept_edits"),
        agent_ui=ui,
        agent=agent,
        _move_to_background=lambda: bg_called.append(True),
    )

    # cycle_mode_action
    assert actions.cycle_mode_action(mode, lambda: invalidated.append("cycle")) == "accept_edits"
    assert mode.notice == ""
    assert invalidated[-1] == "cycle"

    # show_output_action: busy toggles verbose, idle calls show_expanded (or runner)
    actions.show_output_action(mode, lambda: invalidated.append("out"), busy=True)
    ui.toggle_verbose.assert_called_once()
    actions.show_output_action(mode, lambda: invalidated.append("out"), busy=False)
    ui.show_expanded.assert_called_once()

    ran_in_term = []
    actions.show_output_action(
        mode,
        lambda: invalidated.append("out"),
        busy=False,
        in_terminal_runner=lambda fn: ran_in_term.append(fn),
    )
    assert ran_in_term == [ui.show_expanded]

    mode_no_ui = SimpleNamespace(notice="", agent_ui=None)
    actions.show_output_action(mode_no_ui, lambda: invalidated.append("no_ui"))
    assert mode_no_ui.notice == "No tool output yet"
    assert invalidated[-1] == "no_ui"

    # paste_image_action
    buf = SimpleNamespace(insert_text=MagicMock(return_value=None), open_in_editor=MagicMock())
    notice = actions.paste_image_action(
        mode,
        buf,
        lambda: invalidated.append("paste"),
        paste_fn=lambda b: b.insert_text("@img.png ") or "",
    )
    assert notice == "" and mode.notice == ""
    buf.insert_text.assert_called_once_with("@img.png ")

    # open_editor_action
    actions.open_editor_action(buf, editor_fn=lambda b: b.open_in_editor(validate_and_handle=False))
    buf.open_in_editor.assert_called_once_with(validate_and_handle=False)

    # background_shell_action
    assert actions.background_shell_action(mode, busy=False) is False
    assert bg_called == []
    assert actions.background_shell_action(mode, busy=True) is True
    assert bg_called == [True]

    # open_shell_viewer_action
    with patch("joshu.tools.shell_tool.list_background_processes", return_value=[]):
        assert actions.open_shell_viewer_action(submitted.append) is False
        assert submitted == []
    with patch("joshu.tools.shell_tool.list_background_processes", return_value=[object()]):
        assert actions.open_shell_viewer_action(submitted.append) is True
        assert submitted == ["/bashes"]

    # clear_screen_action
    actions.clear_screen_action(lambda: cleared.append(True))
    assert cleared == [True]

    # trigger_rewind_action
    assert actions.trigger_rewind_action(mode, submitted.append, lambda: None) is True
    assert submitted[-1] == "/rewind"


def test_keybindings_and_tui_both_delegate_to_shared_actions(tmp_path, monkeypatch):
    # Re-exports on keybindings remain intact for backward compatibility
    assert keybindings.open_in_editor is actions.open_in_editor
    assert keybindings.paste_image_into is actions.paste_image_into

    mode = _make_mode(tmp_path, monkeypatch)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    tui.invalidate = lambda: None

    bound = {
        tuple(str(getattr(k, "value", k)) for k in b.keys): b for b in tui.key_bindings.bindings
    }
    with patch.object(tui_module, "cycle_mode_action") as mock_cycle:
        bound[("s-tab",)].handler(SimpleNamespace())
        mock_cycle.assert_called_once()

    with patch.object(tui_module, "clear_screen_action") as mock_clear:
        bound[("c-l",)].handler(SimpleNamespace())
        mock_clear.assert_called_once_with(tui.clear_transcript)


# ---------------------------------------------- 2. Live /theme in ResponsiveTUI


def test_theme_command_propagates_live_to_running_tui_style(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    original_theme = mode.config_manager.get("theme", "dark")
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    buf = io.StringIO()
    out = Vt100_Output(buf, get_size=lambda: Size(rows=30, columns=100))

    try:
        mode.config_manager.set("theme", "dark")
        with create_pipe_input() as pipe:

            def run_tui():
                with create_app_session(input=pipe, output=out):
                    tui.run()

            thread = threading.Thread(target=run_tui, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 3.0
                while (tui._app is None or not tui._app.is_running) and time.monotonic() < deadline:
                    time.sleep(0.02)

                initial_style = tui._app.style
                pipe.send_text("/theme light\r")
                deadline = time.monotonic() + 3.0
                while (
                    tui._app.style is initial_style or tui._busy
                ) and time.monotonic() < deadline:
                    time.sleep(0.02)

                assert mode.config_manager.get("theme") == "light"
                assert tui._app.style is not initial_style
                assert dict(tui._app.style.style_rules)["completion-menu"] == ""

                # /config theme dark also propagates live
                light_style = tui._app.style
                pipe.send_text("/config theme dark\r")
                deadline = time.monotonic() + 3.0
                while (tui._app.style is light_style or tui._busy) and time.monotonic() < deadline:
                    time.sleep(0.02)

                assert mode.config_manager.get("theme") == "dark"
                assert tui._app.style is not light_style
                assert "bg:#1f2335" in dict(tui._app.style.style_rules)["completion-menu"]
            finally:
                pipe.send_text("\x04")
                thread.join(timeout=3.0)
        assert not thread.is_alive()
    finally:
        mode.config_manager.set("theme", original_theme)


# --------------------------------------------- 3. type_ahead in ResponsiveTUI


def test_type_ahead_loads_into_tui_input_buffer_after_paste_and_rewind(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)

    # Direct consume_type_ahead prepends cleanly and clears mode.type_ahead
    mode.type_ahead = "@shot.png "
    assert tui.consume_type_ahead() is True
    assert tui.input_buffer.text == "@shot.png "
    assert mode.type_ahead == ""

    # Running inside a real ResponsiveTUI: /paste populates input_buffer via worker finally
    tui.input_buffer.reset()
    img = tmp_path / "clip.png"
    img.write_bytes(b"png")

    with (
        create_pipe_input() as pipe,
        patch("joshu.ui.clipboard.grab_clipboard_image", return_value=img),
    ):

        def run_tui():
            with create_app_session(input=pipe, output=DummyOutput()):
                tui.run()

        thread = threading.Thread(target=run_tui, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 3.0
            while (tui._app is None or not tui._app.is_running) and time.monotonic() < deadline:
                time.sleep(0.02)

            pipe.send_text("/paste\r")
            deadline = time.monotonic() + 3.0
            while (
                str(img) not in tui.input_buffer.text or tui._busy
            ) and time.monotonic() < deadline:
                time.sleep(0.02)

            assert str(img) in tui.input_buffer.text
            assert mode.type_ahead == ""

            # /rewind also pre-fills the dropped request into the TUI input buffer
            pipe.send_text("\x03")  # clear pasted text
            deadline = time.monotonic() + 3.0
            while tui.input_buffer.text and time.monotonic() < deadline:
                time.sleep(0.02)

            fake_rewind = SimpleNamespace(
                prompts=["fix the parser bug"], files=[], restore_point=None
            )
            mode.agent = MagicMock()
            mode.agent.rewind.return_value = fake_rewind
            pipe.send_text("/rewind 1\r")
            deadline = time.monotonic() + 3.0
            while (
                tui.input_buffer.text != "fix the parser bug" or tui._busy
            ) and time.monotonic() < deadline:
                time.sleep(0.02)

            assert tui.input_buffer.text == "fix the parser bug"
            assert mode.type_ahead == ""
        finally:
            pipe.send_text("\x03\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()


# ----------------------------------------------- 4. /loop in ResponsiveTUI


def test_loop_timer_fires_in_tui_and_preserves_user_input(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    ran_prompts = []

    def fake_handle(text: str) -> bool:
        if text.startswith("/"):
            return mode.command_handler.handle_slash_command(text)
        ran_prompts.append(text)
        return True

    mode._handle_user_input = fake_handle
    # Arm a loop that becomes due in 0.15s
    mode.loop = Loop("check build", 300, next_at=time.time() + 0.15)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)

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

            # Type partial input before the loop fires
            pipe.send_text("half typed draft")
            deadline = time.monotonic() + 3.0
            while (not ran_prompts or tui._busy) and time.monotonic() < deadline:
                time.sleep(0.02)

            assert ran_prompts == ["check build"]
            assert mode.loop is not None and mode.loop.runs == 1
            # User's half-typed draft in the TUI input buffer is untouched!
            assert tui.input_buffer.text == "half typed draft"

            # /loop stop cancels the loop timer
            mode.command_handler.handle_slash_command("/loop stop")
            assert mode.loop is None
            assert tui._loop_timer is None
        finally:
            pipe.send_text("\x03\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()


def test_loop_command_runs_immediately_inside_tui(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    ran_prompts = []

    def fake_handle(text: str) -> bool:
        if text.startswith("/"):
            return mode.command_handler.handle_slash_command(text)
        ran_prompts.append(text)
        return True

    mode._handle_user_input = fake_handle
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)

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

            pipe.send_text("/loop 5m check ci\r")
            deadline = time.monotonic() + 3.0
            while (not ran_prompts or tui._busy) and time.monotonic() < deadline:
                time.sleep(0.02)

            assert ran_prompts == ["check ci"]
            assert mode.loop is not None and mode.loop.runs == 1
            assert tui._loop_timer is not None
        finally:
            pipe.send_text("\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert tui._loop_timer is None


# ------------------------------------ 5. cmd_subagent skips KeyListener in TUI


def test_cmd_subagent_skips_key_listener_under_active_tui(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    mode._ensure_agent = MagicMock(return_value=True)
    mode.agent = MagicMock()
    mode.agent.run_subagent.return_value = "subagent result"
    mode.agent_ui = MagicMock()

    fake_tui = object()
    with (
        patch.object(tui_module, "_active_tui", fake_tui),
        patch("joshu.ui.key_listener.KeyListener") as mock_listener,
    ):
        assert mode.command_handler.handle_slash_command("/subagent research inspect logs") is True

    mock_listener.assert_not_called()
    mode.agent.run_subagent.assert_called_once_with("research", "inspect logs")
    mode.agent_ui.show_side_answer.assert_called_once_with(
        "inspect logs", "subagent result", title="research"
    )


# ------------------------------------ 6. cmd_login uses ResponsiveTUI.run_in_terminal


def test_cmd_login_runs_inside_tui_run_in_terminal(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    called_via_tui = []

    class _FakeTUI:
        def run_in_terminal(self, fn):
            called_via_tui.append(True)
            return fn()

    with (
        patch.object(tui_module, "_active_tui", _FakeTUI()),
        patch("joshu.ui.menu.can_show_menu", return_value=True),
        patch("prompt_toolkit.prompt", return_value="nvapi-test-secret"),
        patch("joshu.core.credentials.save_key", return_value=tmp_path / ".env") as mock_save,
    ):
        assert mode.command_handler.handle_slash_command("/login nvidia") is True

    assert called_via_tui == [True]
    mock_save.assert_called_once_with("NVIDIA_API_KEY", "nvapi-test-secret")


def test_responsive_tui_run_in_terminal_suspends_and_resumes(tmp_path, monkeypatch):
    mode = _make_mode(tmp_path, monkeypatch)
    captured = []
    ready = threading.Event()
    done = threading.Event()

    def handle_input(text: str) -> bool:
        if text == "ask-secret":
            ready.set()
            from prompt_toolkit import prompt as pt_prompt

            tui = tui_module.active_tui()
            assert tui is not None
            captured.append(tui.run_in_terminal(lambda: pt_prompt("Key: ", is_password=True)))
            done.set()
        return True

    mode._handle_user_input = handle_input
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)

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

            pipe.send_text("ask-secret\r")
            assert ready.wait(timeout=3.0)
            # Wait until run_in_terminal enters in_terminal()
            deadline = time.monotonic() + 3.0
            while not tui._in_terminal and time.monotonic() < deadline:
                time.sleep(0.02)
            time.sleep(0.05)
            pipe.send_text("my-secret\r")
            assert done.wait(timeout=3.0)

            deadline = time.monotonic() + 3.0
            while (tui._in_terminal or tui._busy) and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            pipe.send_text("\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert captured == ["my-secret"]


# ------------------------------------ 7. agent_ui globals restored in finally


@pytest.mark.parametrize("should_raise", [False, True])
def test_run_agent_restores_agent_ui_globals_in_finally(tmp_path, monkeypatch, should_raise):
    mode = _make_mode(tmp_path, monkeypatch)
    mode._show_message = MagicMock()
    mode.agent = MagicMock()
    mode.agent.permissions.mode = None
    mode.agent_ui = MagicMock()

    sentinel_queued = lambda: ["sentinel"]  # noqa: E731
    sentinel_hint = lambda: "sentinel-hint"  # noqa: E731
    monkeypatch.setattr(agent_ui_module, "queued_messages", sentinel_queued)
    monkeypatch.setattr(agent_ui_module, "input_hint", sentinel_hint)

    observed = {}

    def fake_run(prompt, images=None):
        observed["queued"] = agent_ui_module.queued_messages
        observed["hint"] = agent_ui_module.input_hint
        if should_raise:
            raise RuntimeError("boom")
        return SimpleNamespace(text="ok", metadata={})

    mode.agent.run.side_effect = fake_run

    with patch("joshu.ui.key_listener.KeyListener"):
        if should_raise:
            with pytest.raises(RuntimeError, match="boom"):
                mode._run_agent("hello")
        else:
            assert mode._run_agent("hello") is True

    # During the run, the hooks were wired to this InteractiveMode instance
    assert observed["queued"] is not sentinel_queued
    assert observed["hint"] == mode._mode_hint
    # After the run (success or exception), the module globals are restored
    assert agent_ui_module.queued_messages is sentinel_queued
    assert agent_ui_module.input_hint is sentinel_hint


# ------------------------------------ 8. Consolidated _console() & /search in TUI


def test_command_modules_share_single_dynamic_console_helper():
    assert commands._console is command_registry.get_console
    assert commands_session._console is command_registry.get_console
    assert commands_config._console is command_registry.get_console
    assert commands_runtime._console is command_registry.get_console

    buf = io.StringIO()
    custom = Console(file=buf, width=80, color_system=None)
    original = display.console
    display.console = custom
    try:
        assert commands._console() is custom
        assert commands_session._console() is custom
        assert commands_config._console() is custom
        assert commands_runtime._console() is custom
    finally:
        display.console = original


def test_search_routes_through_display_console_when_tui_active(tmp_path, monkeypatch):
    from joshu.ui.cli_handlers import search_handler

    mode = _make_mode(tmp_path, monkeypatch)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    tui_console = tui._make_console()

    original_display_console = display.console
    original_search_console = search_handler.console
    display.console = tui_console
    try:
        fake_results = {
            "success": True,
            "results": [{"title": "Joshu Docs", "url": "https://example.test", "snippet": "Hi"}],
        }
        with (
            patch.object(tui_module, "_active_tui", tui),
            patch.object(search_handler, "DDGS_AVAILABLE", True),
            patch.object(search_handler, "search_web", return_value=fake_results),
        ):
            assert mode.command_handler.handle_slash_command("/search joshu docs") is True

        # Output landed in the ResponsiveTUI transcript (not raw stdout), with no status garbage
        rendered = "\n".join(tui.render_screen(100, 28))
        assert "Joshu Docs" in rendered
        assert search_handler.console is original_search_console
    finally:
        display.console = original_display_console
