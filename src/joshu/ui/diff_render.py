"""Unified diff rendering, line-counting, and clickable file link helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, List, Optional, Tuple

from rich.markup import escape
from rich.table import Table
from rich.text import Text

from joshu.ui.theme import current_theme, style

MAX_DIFF_LINES = 24
MAX_EXPANDED_DIFF_LINES = 400

_DEFAULT_CURRENT_THEME = current_theme

__all__ = [
    "MAX_DIFF_LINES",
    "MAX_EXPANDED_DIFF_LINES",
    "Diff",
    "_diff_stats",
    "_diff_length",
    "new_file_diff",
    "_relative",
    "_file_link",
    "render_diff",
]


class Diff(str):
    """A diff kept for Ctrl+O: shown colored and in full."""


def _diff_stats(diff: str) -> Tuple[int, int, int]:
    """Single-pass (added, removed, total_body_lines) count for a unified diff."""
    added = removed = total = 0
    for line in diff.splitlines():
        if line.startswith(("---", "+++", "@@")):
            continue
        total += 1
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return added, removed, total


def _diff_length(diff: str) -> int:
    """Lines render_diff shows (headers and hunk markers aside)."""
    return sum(1 for line in diff.splitlines() if not line.startswith(("---", "+++", "@@")))


def new_file_diff(content: str) -> str:
    """A new file's content as a diff of additions."""
    lines = content.splitlines()
    return f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{line}\n" for line in lines)


def _relative(path: str) -> str:
    """A path under the working directory, shown relative to it."""
    try:
        return str(Path(path).resolve().relative_to(Path.cwd().resolve()))
    except (ValueError, OSError):
        return path


def _file_link(path: str) -> str:
    """Markup for a path relative to the working directory, clickable (opens the file)."""
    shown = escape(_relative(path))
    try:
        uri = Path(path).resolve().as_uri()
    except (ValueError, OSError):
        return shown
    return f"[link={uri}]{shown}[/link]"


def _resolve_theme() -> Any:
    """Look up current_theme() once, honoring monkeypatches on joshu.ui.agent_ui."""
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        patched = getattr(agent_ui, "current_theme", None)
        if patched is not None and patched is not _DEFAULT_CURRENT_THEME:
            return patched()
    return current_theme()


def render_diff(diff: str, limit: int, expandable: bool = False) -> Any:
    """
    A unified diff with line numbers: added lines green on a green background,
    removed lines red on red, at most `limit` of them (`expandable`: say
    Ctrl+O shows the rest).
    """
    theme = _resolve_theme()
    add_style = style(theme.diff_add)
    remove_style = style(theme.diff_remove)
    add_row = f"on {theme.diff_add_bg}" if theme.diff_add_bg else None
    remove_row = f"on {theme.diff_remove_bg}" if theme.diff_remove_bg else None
    rows: List[Tuple[str, Text, Optional[str]]] = []
    old_no = new_no = 0
    shown = hidden = 0
    for line in diff.splitlines():
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            try:
                ranges = line.split("@@")[1].split()
                old_no = int(ranges[0].split(",")[0].lstrip("-")) - 1
                new_no = int(ranges[1].split(",")[0].lstrip("+")) - 1
            except (IndexError, ValueError):
                pass
            if rows and shown < limit:
                rows.append(("", Text("⋮", style="dim"), None))
            continue
        if shown >= limit:
            hidden += 1
            continue
        shown += 1
        if line.startswith("+"):
            new_no += 1
            rows.append((str(new_no), Text("+ " + line[1:], style=add_style), add_row))
        elif line.startswith("-"):
            old_no += 1
            rows.append((str(old_no), Text("- " + line[1:], style=remove_style), remove_row))
        else:
            old_no += 1
            new_no += 1
            rows.append((str(new_no), Text("  " + line[1:], style="dim"), None))
    # Colored rows span the width: the table fills it, the number column stays narrow
    width = max((len(number) for number, _, _ in rows), default=1)
    table = Table.grid(padding=(0, 1), expand=bool(add_row or remove_row))
    table.add_column(justify="right", style="dim", no_wrap=True, width=width)
    table.add_column(no_wrap=False, ratio=1)
    for number, text, row_style in rows:
        table.add_row(number, text, style=row_style)
    if hidden:
        more = f"… +{hidden} lines" + (" (ctrl+o to expand)" if expandable else "")
        table.add_row("", Text(more, style="dim"))
    return table
