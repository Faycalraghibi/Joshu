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
