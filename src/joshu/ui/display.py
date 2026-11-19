from __future__ import annotations

from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.text import Text

from joshu.ui.theme import MASCOT, current_theme, style

console = Console()

# Below this many columns the welcome box leaves out the mascot
NARROW_WIDTH = 60


def mascot(color: Optional[str] = None) -> Text:
    """Joshu's mascot, in the theme's mascot color."""
    theme = current_theme()
    return Text("\n".join(MASCOT), style=style(color if color is not None else theme.mascot))


def print_banner(model_name: Optional[str] = None, cwd: Optional[Path] = None) -> None:
    """Minimal Claude-Code-style startup header: version, model/provider, cwd, and quick bar."""
    from joshu import __version__

    theme = current_theme()
    cwd = cwd or Path.cwd()
    model, provider = _model_and_provider(model_name)

    console.print(
        Text.assemble(
            ("  Joshu", style(theme.accent, "bold")),
            (f" v{__version__}", style(theme.dim)),
        ),
        highlight=False,
    )
    meta = " · ".join(part for part in (model, provider) if part)
    if meta:
        console.print(Text(f"  {meta}", style=style(theme.dim)), highlight=False)
    console.print(Text(f"  {cwd}", style=style(theme.dim)), highlight=False)
    console.print()

    bar_parts = [f"Using {model}"] if model else []
    bar_parts += ["/model", "/help", "? for shortcuts"]
    console.print(
        Text.assemble(
            ("▎ ", style(theme.accent)),
            (" · ".join(bar_parts), style(theme.dim)),
        ),
        highlight=False,
    )
    if not _has_instructions(cwd):
        console.print(
            Text(
                "  Run /init to create an AGENTS.md with instructions for Joshu",
                style=style(theme.dim),
            ),
            highlight=False,
        )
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
