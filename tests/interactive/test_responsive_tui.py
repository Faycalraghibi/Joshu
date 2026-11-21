"""Tests for the responsive bottom-docked TUI across narrow, medium, and wide terminal sizes."""

from __future__ import annotations

from unittest.mock import patch

import pytest

pytest.importorskip("prompt_toolkit")

from joshu.ui.interactive import InteractiveMode  # noqa: E402
from joshu.ui.interactive.tui import (  # noqa: E402
    ResponsiveTUI,
    should_use_responsive_tui,
)
from joshu.ui.theme import MASCOT  # noqa: E402


def _make_tui(tmp_path, monkeypatch, mode_name: str = "auto") -> ResponsiveTUI:
    monkeypatch.chdir(tmp_path)
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("claude-sonnet-4-5", sandbox=False, verbose=False)
    mode.config_manager.set("permission_mode", mode_name)
    return ResponsiveTUI(mode, cwd=tmp_path, color_system=None)


@pytest.mark.parametrize(
    "cols, rows, expect_mascot",
    [
        (55, 20, False),  # narrow: mascot collapses (< 60 cols)
        (100, 28, True),  # medium: mascot visible
        (150, 40, True),  # wide: mascot visible
    ],
)
def test_tui_renders_banner_and_bottom_docked_input_at_all_sizes(
    tmp_path, monkeypatch, cols, rows, expect_mascot
):
    tui = _make_tui(tmp_path, monkeypatch)
    grid = tui.render_screen(cols, rows)

    assert len(grid) == rows
    full = "\n".join(grid)
    assert "Welcome to Joshu" in full
    assert (MASCOT[2].strip() in full) is expect_mascot

    # Input dock is anchored at the exact bottom 4 rows:
    # row -4: top hairline rule, row -3: ❯ prompt, row -2: bottom hairline rule, row -1: status bar
    assert grid[-4] == "─" * (cols - 1)
    assert grid[-3].startswith("❯ ")
    assert grid[-2] == "─" * (cols - 1)
    assert "auto mode on" in grid[-1]


def test_tui_live_resize_updates_banner_rules_and_bottom_dock(tmp_path, monkeypatch):
    tui = _make_tui(tmp_path, monkeypatch)

    # Medium 100x28: mascot present, 99-char rules, docked at rows 24..27
    med = tui.render_screen(100, 28)
    assert MASCOT[2].strip() in "\n".join(med)
    assert med[-4] == "─" * 99
    assert med[-3].startswith("❯ ")

    # Resize down to narrow 55x20: mascot hides, 54-char rules, docked at rows 16..19
    narrow = tui.render_screen(55, 20)
    assert MASCOT[2].strip() not in "\n".join(narrow)
    assert "Welcome to Joshu" in "\n".join(narrow)
    assert narrow[-4] == "─" * 54
    assert narrow[-3].startswith("❯ ")

    # Resize up to wide 150x40: mascot returns, 149-char rules, docked at rows 36..39
    wide = tui.render_screen(150, 40)
    assert MASCOT[2].strip() in "\n".join(wide)
    assert wide[-4] == "─" * 149
    assert wide[-3].startswith("❯ ")


def test_tui_messages_pop_up_above_input_bar_and_scroll_upward(tmp_path, monkeypatch):
    tui = _make_tui(tmp_path, monkeypatch)

    for i in range(30):
        tui.append_user_message(f"question {i}")
        tui.append_ansi(f"answer {i}\n")

    grid = tui.render_screen(100, 24)
    viewport = "\n".join(grid[:-4])
    # Newest messages are visible right above the bottom-docked input bar
    assert "question 29" in viewport and "answer 29" in viewport
    # Oldest messages scrolled off the top
    assert "question 0" not in viewport
    # Bottom dock remains fixed
    assert grid[-4] == "─" * 99
    assert grid[-3].startswith("❯ ")

    # Scrolling up reveals earlier messages
    tui._scroll_offset = 40
    scrolled = "\n".join(tui.render_screen(100, 24)[:-4])
    assert "answer 29" not in scrolled


def test_should_use_responsive_tui_gates(monkeypatch):
    monkeypatch.delenv("JOSHU_SIMPLE_UI", raising=False)
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    assert should_use_responsive_tui(True) is True
    assert should_use_responsive_tui(False) is False

    monkeypatch.setenv("JOSHU_SIMPLE_UI", "1")
    assert should_use_responsive_tui(True) is False

    monkeypatch.delenv("JOSHU_SIMPLE_UI", raising=False)
    monkeypatch.setattr("sys.stdout.isatty", lambda: False)
    assert should_use_responsive_tui(True) is False


def test_tui_sanitizes_osc_and_non_sgr_csi_escapes(tmp_path, monkeypatch):
    tui = _make_tui(tmp_path, monkeypatch)
    tui.append_ansi(
        "\x1b]9;4;3;0\x07\x1b[?25l\x1b[32mhello\x1b[0m\r\n"
        "\x1b[?25h\x1b]8;;https://example.com\x1b\\link\x1b]8;;\x1b\\\n"
    )
    rendered = "\n".join(tui.render_screen(100, 28))
    assert "hello" in rendered and "link" in rendered
    for bad in ("9;4;", "25l", "25h", "^M", "\r", "\x07"):
        assert bad not in rendered


def test_tui_streaming_has_no_raw_escapes_and_uses_full_width(tmp_path, monkeypatch):
    from joshu.core.agent import AgentResponse
    from joshu.core.llm_client import AssistantTurn
    from joshu.ui.agent_ui import ConsoleAgentUI

    tui = _make_tui(tmp_path, monkeypatch)
    tui._last_cols, tui._last_rows = 160, 30
    con = tui._make_console()
    ui = ConsoleAgentUI(con)
    ui.set_external_live(tui.invalidate)
    tui.mode.agent_ui = ui

    ui.begin_request()
    ui.on_model_start()
    ui.on_reasoning("analyzing code path")
    mid_thinking = "\n".join(tui.render_screen(160, 30))
    assert "analyzing code path" in mid_thinking
    assert mid_thinking.count("Thinking…") == 1
    assert ui._live is None  # Rich Live must NOT run inside ResponsiveTUI

    ui.on_text("Hello **world** from streaming reply!")
    mid_writing = "\n".join(tui.render_screen(160, 30))
    assert "Hello world from streaming reply!" in mid_writing
    assert mid_writing.count("Writing…") == 1
    for bad in ("25l", "25h", "^M", "9;4;", "\r", "\x07"):
        assert bad not in mid_writing

    ui.on_turn_end(AssistantTurn())
    ui.end_request()
    ui.expandable.append(("Bash(pytest)", "long output"))
    ui.print_footer(
        AgentResponse(
            text="Hello world from streaming reply!",
            metadata={
                "request_usage": {
                    "prompt_tokens": 12000,
                    "cached_tokens": 8000,
                    "completion_tokens": 450,
                },
                "tool_calls": 2,
                "cost_usd": 0.0123,
                "model": "claude-sonnet-4-5",
            },
        )
    )

    final_grid = tui.render_screen(160, 30)
    final_text = "\n".join(final_grid)
    assert "Hello world from streaming reply!" in final_text
    assert "Writing…" not in final_text
    assert "Thinking…" not in final_text
    for bad in ("25l", "25h", "^M", "9;4;", "\r", "\x07"):
        assert bad not in final_text
    # Full 160-col width: footer including "ctrl+o for full output" stays on one single line
    footer_lines = [line for line in final_grid if "ctrl+o for full output" in line]
    assert len(footer_lines) == 1
    assert "claude-sonnet-4-5" in footer_lines[0]


def test_tui_dynamic_console_width_updates_on_resize(tmp_path, monkeypatch):
    tui = _make_tui(tmp_path, monkeypatch)
    con = tui._make_console()

    tui.render_screen(160, 30)
    assert con.width == 160

    tui.render_screen(70, 20)
    assert con.width == 70


def test_tui_up_down_recalls_submitted_and_persisted_history(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from joshu.ui.interactive import InteractiveMode
    from joshu.ui.interactive.history import JsonHistory

    monkeypatch.chdir(tmp_path)
    hist_path = tmp_path / "input_history.json"
    hist = JsonHistory(storage_path=hist_path)
    hist.store_string("persisted one")
    hist.store_string("persisted two")

    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("claude-sonnet-4-5", sandbox=False, verbose=False)
    mode.prompt_history = JsonHistory(storage_path=hist_path)
    mode._handle_user_input = MagicMock(return_value=True)

    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)

    # Startup recalls persisted history with Up/Down
    tui.input_buffer.auto_up()
    assert tui.input_buffer.text == "persisted two"
    tui.input_buffer.auto_up()
    assert tui.input_buffer.text == "persisted one"
    tui.input_buffer.auto_down()
    assert tui.input_buffer.text == "persisted two"
    tui.input_buffer.auto_down()
    assert tui.input_buffer.text == ""

    # Submitting 2 messages makes them immediately recallable via Up / Up / Down
    tui._record_and_reset_input("first prompt")
    tui._record_and_reset_input("second prompt")
    assert tui.input_buffer.text == ""

    tui.input_buffer.auto_up()
    assert tui.input_buffer.text == "second prompt"
    tui.input_buffer.auto_up()
    assert tui.input_buffer.text == "first prompt"
    tui.input_buffer.auto_down()
    assert tui.input_buffer.text == "second prompt"
