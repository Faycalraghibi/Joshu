"""Tests for TUI responsiveness: instant type-ahead echo, debounced live refresh, resize handling."""

from __future__ import annotations

import io
import time
from unittest.mock import MagicMock

from rich.console import Console

from joshu.ui.agent_ui import (
    LIVE_REFRESH_MIN_INTERVAL,
    ConsoleAgentUI,
    _StreamView,
    _Working,
)
from joshu.ui.key_listener import CTRL_U, DELETE, END, HOME, LEFT, RIGHT, KeyListener


def _terminal_ui(width: int = 80):
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=width, color_system=None)
    return ConsoleAgentUI(console), buf


# ------------------------------------------------ KeyListener on_change


def test_key_listener_on_change_fires_for_edits_and_skips_noops():
    changes = []
    listener = KeyListener(on_change=lambda: changes.append(1))

    # No-op on empty buffer
    assert listener._add("\x08") is False
    assert listener._add(LEFT) is False
    assert listener._add(DELETE) is False

    # Printable characters and edits change state
    assert listener._add("h") is True
    assert listener._add("i") is True
    assert listener._add(LEFT) is True
    assert listener._add(HOME) is True
    assert listener._add(END) is True
    assert listener._add(RIGHT) is False  # already at end
    assert listener._add("\x08") is True
    assert listener._add(CTRL_U) is True
    assert listener._add(CTRL_U) is False  # already empty


def test_key_listener_loop_invokes_on_change_and_survives_errors(monkeypatch):
    from joshu.ui import key_listener as kl

    keys = iter(["a", "b", None])
    seen = []

    def fake_read_key(_timeout):
        try:
            return next(keys)
        except StopIteration:
            return None

    def flaky_on_change():
        seen.append(listener.typed)
        if len(seen) == 1:
            raise RuntimeError("transient ui error")

    monkeypatch.setattr(kl, "_read_key", fake_read_key)
    monkeypatch.setattr(kl, "_is_terminal", lambda: True)

    listener = KeyListener(on_change=flaky_on_change)
    with listener:
        deadline = time.monotonic() + 1.0
        while len(seen) < 2:
            assert time.monotonic() < deadline, "on_change was not called for both keys"
            time.sleep(0.01)
        # pause() must still work cleanly while listener is active
        with listener.pause():
            assert listener.typed == "ab"

    assert seen == ["a", "ab"]


# ----------------------------------------- debounced refresh_live + Ctrl+O


def test_refresh_live_debounces_bursts_and_toggle_verbose_forces_refresh():
    ui, _ = _terminal_ui()
    live = MagicMock()
    ui._live = live

    ui.refresh_live()
    ui.refresh_live()
    ui.refresh_live()
    assert live.refresh.call_count == 1

    # After the debounce window, refresh_live fires again
    time.sleep(LIVE_REFRESH_MIN_INTERVAL + 0.01)
    ui.refresh_live()
    assert live.refresh.call_count == 2

    # Ctrl+O (toggle_verbose) forces an immediate refresh even within debounce window
    ui.toggle_verbose()
    assert ui.verbose is True
    assert live.refresh.call_count == 3


# ----------------------------------------- _StreamView resize invalidation


def test_stream_view_invalidates_cache_on_terminal_resize(monkeypatch):
    ui, _ = _terminal_ui(width=80)
    ui._live = MagicMock()
    working = _Working("Writing")
    view = _StreamView(ui, working)
    ui.on_text(
        "This is a moderately long streaming paragraph that should wrap cleanly when the terminal narrows."
    )

    calls = 0
    real_block = ui._message_block

    def counting_block(text: str, first: bool):
        nonlocal calls
        calls += 1
        return real_block(text, first=first)

    monkeypatch.setattr(ui, "_message_block", counting_block)

    # Initial render at width=80 (and cached repeat at width=80)
    list(ui.console.render_lines(view, ui.console.options))
    list(ui.console.render_lines(view, ui.console.options))
    assert calls == 1

    # Simulate terminal resize to width=40 -> must invalidate cache and re-wrap
    narrow_opts = ui.console.options.update_width(40)
    narrow_lines = list(ui.console.render_lines(view, narrow_opts))
    assert calls == 2

    # Cached repeat at width=40 stays cached
    list(ui.console.render_lines(view, narrow_opts))
    assert calls == 2

    # Verify wrapped output fits the narrower width
    for line in narrow_lines:
        rendered = "".join(seg.text for seg in line)
        assert len(rendered) <= 40


# ----------------------------------------- Quiet MCP bar indicator


def test_mcp_tool_count_shows_quietly_in_activity_bar(monkeypatch):
    from unittest.mock import patch

    from joshu.mcp import startup
    from joshu.ui.interactive import InteractiveMode

    startup.reset()
    monkeypatch.setattr(startup, "_registered_count", 4)
    try:
        with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
            mode = InteractiveMode("test-model", sandbox=False, verbose=False)
        assert "4 MCP tools" in mode.activity_text()
    finally:
        startup.reset()


# ----------------------------------------- POSIX redirected stdin + TUI sub-apps


def test_key_listener_raw_mode_handles_redirected_stdin(monkeypatch):
    import sys
    import types

    from joshu.ui import key_listener as kl

    class _PseudoStdin:
        def fileno(self):
            raise io.UnsupportedOperation("redirected stdin is pseudofile, has no fileno()")

    fake_termios = types.SimpleNamespace(
        error=OSError,
        ECHO=8,
        TCSANOW=0,
        TCSADRAIN=1,
        tcgetattr=MagicMock(),
        tcsetattr=MagicMock(),
    )
    fake_tty = types.SimpleNamespace(setcbreak=MagicMock())

    monkeypatch.setattr(kl.os, "name", "posix")
    monkeypatch.setattr(kl.sys, "stdin", _PseudoStdin())
    monkeypatch.setitem(sys.modules, "termios", fake_termios)
    monkeypatch.setitem(sys.modules, "tty", fake_tty)

    listener = KeyListener()
    listener._enter_raw()
    assert listener._term_state is None

    # _leave_raw must also tolerate a redirected stdin and clear _term_state
    listener._term_state = [0, 0, 0, 0]
    listener._leave_raw()
    assert listener._term_state is None


def test_responsive_tui_vim_mode_toggle_and_normal_edit():
    import threading
    from unittest.mock import patch

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.enums import EditingMode
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.key_binding.vi_state import InputMode
    from prompt_toolkit.output.vt100 import Vt100_Output

    from joshu.ui.interactive.interactive_mode import InteractiveMode
    from joshu.ui.interactive.tui import ResponsiveTUI

    buf = io.StringIO()
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("test-model", sandbox=False, verbose=False)
    original_vim = mode.config_manager.get("vim_mode", False)
    mode.config_manager.save_config = MagicMock()
    mode._start_background_work = MagicMock()
    tui = ResponsiveTUI(mode, color_system=None)
    out = Vt100_Output(buf, get_size=lambda: Size(rows=40, columns=120))

    try:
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

                pipe.send_text("/vim\r")
                deadline = time.monotonic() + 3.0
                while (
                    not mode.vim_enabled
                    or tui._busy
                    or tui._app is None
                    or tui._app.editing_mode != EditingMode.VI
                ) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert mode.vim_enabled is True
                assert tui._app is not None
                assert tui._app.editing_mode == EditingMode.VI

                pipe.send_text("/xcost\x1b")
                time.sleep(0.7)
                pipe.send_text("0lx")
                deadline = time.monotonic() + 3.0
                while tui.input_buffer.text != "/cost" and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert tui.input_buffer.text == "/cost"
                assert tui._app is not None
                assert tui._app.vi_state.input_mode == InputMode.NAVIGATION
                grid = tui.render_screen(120, 40)
                assert any("N /cost" in line for line in grid)

                pipe.send_text("\r")
                deadline = time.monotonic() + 3.0
                while (
                    "No agent conversation yet." not in buf.getvalue()
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.02)
            finally:
                pipe.send_text("\x04")
                thread.join(timeout=3.0)

        assert not thread.is_alive()
        assert "No agent conversation yet." in buf.getvalue()
    finally:
        mode.config_manager.set("vim_mode", original_vim)


def test_responsive_tui_suspends_for_nested_menus_and_viewer():
    import threading
    from unittest.mock import patch

    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from joshu.ui import menu as menu_mod
    from joshu.ui.interactive.interactive_mode import InteractiveMode
    from joshu.ui.interactive.tui import ResponsiveTUI
    from joshu.ui.shell_viewer import run_viewer

    picked = []
    menu1_ready = threading.Event()
    menu2_ready = threading.Event()
    viewer_ready = threading.Event()
    viewer_done = threading.Event()

    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("test-model", sandbox=False, verbose=False)
    mode.config_manager.save_config = MagicMock()
    mode._start_background_work = MagicMock()

    def handle_input(text: str) -> bool:
        if text == "ask":
            menu1_ready.set()
            picked.append(menu_mod.menu("DB?", [("Postgres", "Postgres"), ("SQLite", "SQLite")]))
            menu2_ready.set()
            picked.append(
                menu_mod.multi_menu(
                    "Extras?", [("Docker", "Docker"), ("CI", "CI"), ("Docs", "Docs")]
                )
            )
            return True
        if text == "shells":
            viewer_ready.set()
            run_viewer()
            picked.append("viewer_closed")
            viewer_done.set()
            return True
        return True

    mode._handle_user_input = handle_input
    tui = ResponsiveTUI(mode, color_system=None)

    with create_pipe_input() as pipe, patch.object(menu_mod, "can_show_menu", return_value=True):

        def run_tui():
            with create_app_session(input=pipe, output=DummyOutput()):
                tui.run()

        thread = threading.Thread(target=run_tui, daemon=True)
        thread.start()

        def wait_sub_app(prev_sub=None):
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                sub = tui._sub_app
                if (
                    sub is not None
                    and sub is not prev_sub
                    and sub.is_running
                    and sub.renderer._last_screen is not None
                ):
                    return sub
                time.sleep(0.02)
            raise AssertionError("sub_app did not start in time")

        try:
            deadline = time.monotonic() + 3.0
            while (tui._app is None or not tui._app.is_running) and time.monotonic() < deadline:
                time.sleep(0.02)

            pipe.send_text("ask\r")
            assert menu1_ready.wait(timeout=3.0)
            sub1 = wait_sub_app()
            pipe.send_text("2")
            assert menu2_ready.wait(timeout=3.0)
            sub2 = wait_sub_app(prev_sub=sub1)
            pipe.send_text("13\r")

            deadline = time.monotonic() + 3.0
            while (
                len(picked) < 2 or tui._sub_app is not None or tui._busy
            ) and time.monotonic() < deadline:
                time.sleep(0.02)

            pipe.send_text("shells\r")
            assert viewer_ready.wait(timeout=3.0)
            wait_sub_app(prev_sub=sub2)
            pipe.send_text("\x1b")
            assert viewer_done.wait(timeout=3.0)

            deadline = time.monotonic() + 3.0
            while (tui._sub_app is not None or tui._busy) and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            sub = tui._sub_app
            if sub is not None and sub.is_running:
                pipe.send_text("\x1b")
                time.sleep(0.6)
            pipe.send_text("\x04")
            thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert picked == ["SQLite", ["Docker", "Docs"], "viewer_closed"]
