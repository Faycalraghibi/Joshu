"""The input area: prompt line, rules around it and the hint line below."""

from __future__ import annotations

import shutil
from typing import List, Optional, Tuple

try:
    from prompt_toolkit.styles import Style

    PROMPT_TOOLKIT_AVAILABLE = True
except ImportError:
    Style = None
    PROMPT_TOOLKIT_AVAILABLE = False

FormattedText = List[Tuple[str, str]]

# Mode name -> (hint shown under the input, style class)
MODE_HINTS = {
    "default": ("? for shortcuts", "class:hint"),
    "accept_edits": ("⏵⏵ accept edits on (shift+tab to cycle)", "class:mode-edits"),
    "auto": ("⏵⏵ auto mode on (shift+tab to cycle)", "class:mode-edits"),
    "plan": ("⏸ plan mode on (shift+tab to cycle)", "class:mode-plan"),
    "bypass": ("⏵⏵ bypass permissions on (shift+tab to cycle)", "class:mode-bypass"),
    "ask": ("ask mode: answers without tools (shift+tab for agent mode)", "class:mode-plan"),
}

SHORTCUTS = """\
  !  run a shell command        /  commands           @  attach a file or image
  alt+enter or \\+enter  new line          alt+v  paste an image
  esc  interrupt the agent      shift+tab  cycle modes (default, accept edits, auto, plan)
  tab  complete commands        ctrl+r  search history        ctrl+g  edit in $EDITOR
  ctrl+o  full tool output      ctrl+l  clear the screen
  ctrl+c  clear input (twice on an empty prompt to exit)
  ctrl+d  exit"""


def get_style():
    """prompt_toolkit styles for the input area, from the current theme."""
    if not PROMPT_TOOLKIT_AVAILABLE:
        return None
    from joshu.ui.theme import current_theme

    theme = current_theme()

    def color(value: str, extra: str = "") -> str:
        return " ".join(part for part in (value, extra) if part)

    return Style.from_dict(
        {
            "prompt": color(theme.accent, "bold"),
            "rule": color(theme.rule),
            "hint": color(theme.dim),
            "model": color(theme.dim),
            "notice": color(theme.warning),
            "mode-edits": color(theme.edits),
            "mode-plan": color(theme.plan),
            "mode-bypass": color(theme.bypass),
            "placeholder": color(theme.dim, "italic"),
            "bottom-toolbar": "noreverse",
            "normal-mode": color(theme.secondary, "bold"),
            "completion-menu": "bg:#1f2335 #c0caf5" if theme.name == "dark" else "",
            "completion-menu.completion.current": color(theme.accent, "reverse"),
            "completion-menu.meta.completion": color(theme.dim),
        }
    )


def terminal_width(default: int = 80) -> int:
    """Live terminal width from the active prompt_toolkit app, or shutil fallback."""
    if PROMPT_TOOLKIT_AVAILABLE:
        try:
            from prompt_toolkit.application.current import get_app_or_none

            app = get_app_or_none()
            if app is not None and app.is_running:
                cols = app.output.get_size().columns
                if cols > 0:
                    return cols
        except Exception:
            pass
    return shutil.get_terminal_size((default, 24)).columns


def _rule(width: Optional[int] = None) -> str:
    cols = terminal_width() if width is None else width
    return "─" * max(10, cols - 1)


def prompt_message(vim_normal: bool = False, multiline: bool = False) -> FormattedText:
    """Top hairline rule, then the `❯ ` prompt."""
    marker = "N " if vim_normal else ("… " if multiline else "❯ ")
    style = "class:normal-mode" if vim_normal else "class:prompt"
    return [("class:rule", _rule() + "\n"), (style, marker)]


def status_bar_fragments(
    mode: str,
    model: str = "",
    notice: str = "",
    status: str = "",
    activity: str = "",
    width: Optional[int] = None,
) -> FormattedText:
    """Single-line status bar: mode hint + activity on the left, status/model on the right."""
    hint, style = MODE_HINTS.get(mode, MODE_HINTS["default"])
    if notice:
        hint, style = notice, "class:notice"
    cols = max(10, (terminal_width() if width is None else width) - 1)
    left = "  " + hint
    extra = f"  ·  {activity}" if activity else ""
    room = max(0, cols - len(left) - 2)
    if len(extra) > room // 2:
        extra = extra[: max(0, room // 2 - 1)] + "…" if room >= 2 else ""
    room = max(0, room - len(extra))
    right_raw = status or model
    right = (
        right_raw if len(right_raw) <= room else (right_raw[: room - 1] + "…" if room > 1 else "")
    )
    gap = " " * max(1, cols - len(left) - len(extra) - len(right))
    return [
        (style, left),
        ("class:hint", extra),
        ("", gap),
        ("class:model", right),
    ]


def bottom_toolbar(
    mode: str,
    model: str = "",
    notice: str = "",
    status: str = "",
    activity: str = "",
    width: Optional[int] = None,
) -> FormattedText:
    """
    Bottom rule, then the mode hint and `activity` (todo progress, background
    shells) on the left and the status line (or model) on the right.
    """
    return [("class:rule", _rule(width) + "\n")] + status_bar_fragments(
        mode, model, notice, status, activity, width=width
    )


PLACEHOLDER = 'Try "refactor <filepath>"'
