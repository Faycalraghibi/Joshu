"""
Search command handler for Joshu CLI.
Provides web search through the configured provider (DuckDuckGo by default).
"""

from __future__ import annotations

import logging
from typing import Optional

from rich.console import Console
from rich.panel import Panel

from joshu.core.config import get_config_manager
from joshu.tools.web_search import DDGS_AVAILABLE, search_web

logger = logging.getLogger(__name__)
console = Console()
_DEFAULT_CONSOLE = console


def _resolve_console(override: Optional[Console] = None) -> Console:
    """Resolve the Rich console for search output.

    Honors an explicit `override`, any monkeypatch on `search_handler.console`,
    and otherwise routes through `display.get_console()` when ResponsiveTUI is active.
    """
    if override is not None:
        return override
    if console is not _DEFAULT_CONSOLE:
        return console
    try:
        from joshu.ui.interactive.tui import active_tui

        if active_tui() is not None:
            from joshu.ui.display import get_console

            return get_console()
    except Exception:
        pass
    return console


def handle_search_command(
    query: str,
    max_results: Optional[int] = None,
    *,
    console: Optional[Console] = None,
) -> None:
    """
    Handle the search command from CLI.

    Args:
        query: Search query string
        max_results: Optional maximum number of results to show (overrides config)
        console: Optional Rich console override
    """
    out = _resolve_console(console)
    config_manager = get_config_manager()

    if not config_manager.get("web_search_enabled", True):
        out.print("[yellow]⚠[/yellow] Web search is disabled in configuration.")
        out.print(
            "[dim]Enable it with:[/dim] [cyan]joshu config --set web_search_enabled=true[/cyan]"
        )
        return

    if not DDGS_AVAILABLE:
        out.print("[red]✗[/red] Web search library not installed.")
        out.print("[dim]Install with:[/dim] [cyan]pip install ddgs[/cyan]")
        out.print(
            "[dim]Or:[/dim] [cyan]pip install -e .[/cyan] [dim]to install all dependencies[/dim]"
        )
        return

    if max_results is None:
        max_results = config_manager.get("web_search_max_results", 5)

    timeout = config_manager.get("web_search_timeout", 10)

    out.print(f"[bold]🔍 Searching for:[/bold] {query}")
    out.print()

    try:
        with out.status("[bold cyan]Searching the web...", spinner="dots"):
            result = search_web(query, max_results=max_results, timeout=timeout)
    except Exception as e:
        out.print(f"[red]✗ Search failed:[/red] {str(e)}")
        logger.error(f"Search error: {e}", exc_info=True)
        return

    if not result.get("success"):
        error_msg = result.get("error", "Unknown error")
        out.print(f"[red]✗ Search failed:[/red] {error_msg}")
        return

    results = result.get("results", [])

    if not results:
        out.print(f"[yellow]No results found for:[/yellow] {query}")
        out.print("[dim]Try rephrasing your search query or using different keywords.[/dim]")
        return

    out.print(
        f"[bold green]✓[/bold green] Found {len(results)} result{'s' if len(results) != 1 else ''}:"
    )
    out.print()

    for idx, item in enumerate(results, 1):
        title = item.get("title", "No title")
        url = item.get("url", "")
        snippet = item.get("snippet", "No description available")

        panel_content = f"[bold]{title}[/bold]\n"
        panel_content += f"[dim]{url}[/dim]\n\n"
        panel_content += f"{snippet}"

        panel = Panel(
            panel_content, title=f"[cyan]Result {idx}[/cyan]", border_style="blue", padding=(0, 1)
        )

        out.print(panel)
        out.print()

    out.print("[dim]💡 Tip: Use [cyan]--max-results N[/cyan] to show more or fewer results[/dim]")
