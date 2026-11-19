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


# ----------------------------------------- Claude-Code-style bottom-pinned TUI


def test_pin_input_to_bottom_only_emits_padding_on_real_tty(monkeypatch):
    import os

    from joshu.ui.interactive.prompt import pin_input_to_bottom

    buf = io.StringIO()
    buf.isatty = lambda: False  # type: ignore[method-assign]
    monkeypatch.setattr("sys.stdout", buf)
    pin_input_to_bottom(header_lines=8, input_lines=4)
    assert buf.getvalue() == ""

    tty_buf = io.StringIO()
    tty_buf.isatty = lambda: True  # type: ignore[method-assign]
    monkeypatch.setattr("sys.stdout", tty_buf)
    monkeypatch.setattr(
        "shutil.get_terminal_size", lambda fallback=(80, 24): os.terminal_size((120, 30))
    )
    pin_input_to_bottom(header_lines=8, input_lines=4)
    assert tty_buf.getvalue() == "\n" * 18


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
