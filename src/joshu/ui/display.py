from __future__ import annotations

import io
from pathlib import Path
from typing import List, Optional

from rich.console import Console, Group, RenderableType
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from joshu.ui.theme import GLYPH, MASCOT, current_theme, style

console = Console()

# Below this many columns the welcome box leaves out the mascot
NARROW_WIDTH = 60


def get_console() -> Console:
    """Return the active display console (honors ResponsiveTUI's console swap)."""
    return console


def err_console() -> Console:
    """Return a Rich console writing to stderr."""
    return Console(stderr=True)


def mascot(color: Optional[str] = None) -> Text:
    """Joshu's mascot, in the theme's mascot color."""
    theme = current_theme()
    return Text("\n".join(MASCOT), style=style(color if color is not None else theme.mascot))


def _banner_renderables(
    width: int, model_name: Optional[str] = None, cwd: Optional[Path] = None
) -> List[RenderableType]:
    """Build the boxed mascot banner (hiding mascot when width < NARROW_WIDTH) and first-run tips."""
    from joshu import __version__

    theme = current_theme()
    cwd = cwd or Path.cwd()
    model, provider = _model_and_provider(model_name)

    info = [
        Text.assemble(
            (f"{GLYPH} ", style(theme.accent)),
            ("Welcome to Joshu", "bold"),
            (f"  v{__version__}", style(theme.dim)),
        ),
        Text("/help for commands · ? for shortcuts · shift+tab to switch mode", style(theme.dim)),
        Text(""),
        Text.assemble(("cwd    ", style(theme.dim)), str(cwd)),
    ]
    if model:
        info.append(
            Text.assemble(("model  ", style(theme.dim)), model, (f"  {provider}", style(theme.dim)))
        )

    # The box spans the terminal; on narrow terminals the mascot makes room for the text
    body: RenderableType
    if width >= NARROW_WIDTH:
        layout = Table.grid(padding=(0, 2), expand=True)
        layout.add_column(no_wrap=True)
        layout.add_column(ratio=1)
        layout.add_row(mascot(), Group(*info))
        body = layout
    else:
        body = Group(*info)

    items: List[RenderableType] = [
        Panel(body, border_style=style(theme.accent), expand=True, padding=(0, 2))
    ]
    if not _has_instructions(cwd):
        tips = [
            "Run /init to create an AGENTS.md with instructions for Joshu",
            "Ask about your code, or ask Joshu to change it",
            "Press Esc to interrupt, /rewind to undo a request",
        ]
        items.append(Text(" Tips for getting started:", style(theme.dim)))
        for number, tip in enumerate(tips, 1):
            items.append(Text(f"  {number}. {tip}", style(theme.dim)))
    return items


def render_banner_ansi(
    width: int,
    model_name: Optional[str] = None,
    cwd: Optional[Path] = None,
    *,
    color_system: Optional[str] = "truecolor",
) -> str:
    """Render the welcome banner to ANSI text sized dynamically to `width` columns."""
    buf = io.StringIO()
    temp = Console(
        file=buf,
        width=max(20, width),
        force_terminal=color_system is not None,
        color_system=color_system,  # type: ignore[arg-type]
    )
    for item in _banner_renderables(max(20, width), model_name=model_name, cwd=cwd):
        temp.print(item)
    return buf.getvalue()


def print_banner(model_name: Optional[str] = None, cwd: Optional[Path] = None) -> None:
    """Welcome box: mascot, version, working directory and model, plus first-run tips."""
    for item in _banner_renderables(console.width, model_name=model_name, cwd=cwd):
        console.print(item)
    console.print()


def _model_and_provider(model_name: Optional[str]) -> tuple:
    try:
        from joshu.core.config import get_config_manager
        from joshu.core.providers import DEFAULT_PROVIDER

        config = get_config_manager()
        provider = config.get("provider") or DEFAULT_PROVIDER
        return model_name or config.get("model") or "", provider
    except Exception:
        return model_name or "", ""


def _has_instructions(cwd: Path) -> bool:
    try:
        from joshu.core.instructions import instruction_files

        return bool(instruction_files(cwd))
    except Exception:
        return True
