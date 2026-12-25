"""Shared console-injected presentation and input-preparation helpers for CLI and slash commands."""

from __future__ import annotations

import platform
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, List, NamedTuple, Optional, Sequence, Union

if TYPE_CHECKING:
    from rich.console import Console
    from rich.text import Text


class PromptInputs(NamedTuple):
    """Prepared prompt text with resolved image attachments and attached file display names."""

    prompt: str
    images: List[Path]
    files: List[str]


def coerce_config_value(raw: str) -> Any:
    """Coerce a CLI or slash-command config string to bool, int, float, or str.

    Handles version-like strings (e.g. ``"1.2.3"``) and non-ASCII digits safely
    without raising ``ValueError``.
    """
    lower = raw.lower()
    if lower in ("true", "false"):
        return lower == "true"
    if raw.isascii() and raw.isdigit():
        return int(raw)
    if raw.isascii() and raw.count(".") == 1 and raw.replace(".", "", 1).isdigit():
        try:
            return float(raw)
        except ValueError:
            return raw
    return raw


def prepare_prompt_inputs(
    prompt: str,
    images: Sequence[Union[str, Path]] = (),
    cwd: Optional[Path] = None,
    *,
    validate_images: bool = False,
) -> PromptInputs:
    """Run the shared ``@image`` + ``@server:resource`` + ``@file`` attachment pipeline.

    Explicit ``images`` (such as ``--image`` CLI options) are placed before inline
    ``@image`` references found in ``prompt``. When ``validate_images`` is True,
    every resolved image path is validated via ``image_part`` (raising
    ``ImageError`` on missing, unsupported, or oversized images).
    """
    from joshu.core.file_refs import attach_file_refs
    from joshu.core.images import find_image_refs, image_part
    from joshu.mcp.extras import with_resources

    base_dir = cwd if cwd is not None else Path.cwd()
    prompt, referenced = find_image_refs(prompt, cwd=base_dir)
    prompt = with_resources(prompt)
    prompt, files = attach_file_refs(prompt, cwd=base_dir)
    attached = [Path(p).expanduser() for p in images] + list(referenced)
    if validate_images:
        for path in attached:
            image_part(path)
    return PromptInputs(prompt=prompt, images=attached, files=files)


def check_line(ok: Optional[bool], label: str, detail: str = "") -> Text:
    """Build a styled diagnostic check line (``✓`` / ``✗`` / ``!``) for doctor output."""
    from rich.text import Text

    from joshu.ui.theme import current_theme, style

    theme = current_theme()
    if ok is True:
        mark, color = "✓", theme.success
    elif ok is False:
        mark, color = "✗", theme.error
    else:
        mark, color = "!", theme.warning
    line = Text.assemble((f"  {mark} ", style(color, "bold")), label)
    if detail:
        line.append(f"  {detail}", style="dim")
    return line


def render_status(
    console: Console,
    *,
    config: Any = None,
    cwd: Optional[Path] = None,
    version_text: Optional[str] = None,
    directory: Optional[str] = None,
    session_id: Optional[str] = None,
    model: Optional[str] = None,
    mode: Optional[str] = None,
    skills_count: Optional[int] = None,
    mcp_count: Optional[int] = None,
) -> None:
    """Render Joshu version, provider, model, mode, and loaded configuration."""
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text

    from joshu import __version__
    from joshu.core.auto_memory import list_memories
    from joshu.core.config import get_config_manager
    from joshu.core.instructions import instruction_files
    from joshu.core.providers import DEFAULT_PROVIDER
    from joshu.core.skills import discover_skills
    from joshu.ui.theme import GLYPH, current_theme, style

    cfg = config if config is not None else get_config_manager()
    base_dir = cwd if cwd is not None else Path.cwd()
    theme = current_theme()

    rows: List[tuple[str, str]] = [
        ("Version", version_text if version_text is not None else f"Joshu v{__version__}"),
    ]
    if directory is not None:
        rows.append(("Directory", directory))
    if session_id is not None:
        rows.append(("Session", session_id))
    rows.extend(
        [
            ("Provider", str(cfg.get("provider") or DEFAULT_PROVIDER)),
            ("Model", model if model is not None else str(cfg.get("model") or "-")),
            (
                "Mode",
                (
                    mode if mode is not None else str(cfg.get("permission_mode") or "default")
                ).replace("_", " "),
            ),
            ("Theme", theme.name),
        ]
    )
    files = [str(p) for p in instruction_files(base_dir)]
    rows.append(("Instructions", "\n".join(files) if files else "none (run /init)"))
    rows.append(
        (
            "Memory",
            f"{len(list_memories('project'))} project, {len(list_memories('user'))} user",
        )
    )
    count_skills = skills_count if skills_count is not None else len(discover_skills())
    rows.append(("Skills", str(count_skills)))
    if mcp_count is not None:
        rows.append(("MCP servers", str(mcp_count)))
    layers = getattr(cfg, "layers", []) or []
    rows.append(("Config", "\n".join(f"{name}: {path}" for name, path in layers) or "-"))

    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim", no_wrap=True)
    table.add_column()
    for key, value in rows:
        table.add_row(Text(key), Text(str(value)))
    console.print(Panel(table, title=f"{GLYPH} Joshu status", border_style=style(theme.accent)))


def render_doctor(
    console: Console,
    *,
    offline: bool = False,
    config: Any = None,
) -> None:
    """Run environment, provider, API key, model, tool, and config diagnostics."""
    from rich.text import Text

    from joshu.core.config import get_config_manager
    from joshu.core.lsp import get_lsp_manager
    from joshu.core.model_catalog import check_model, resolve_named_model
    from joshu.core.providers import DEFAULT_PROVIDER, ProviderError, get_providers
    from joshu.ui.theme import GLYPH

    cfg = config if config is not None else get_config_manager()
    console.print(Text(f"{GLYPH} Checking your setup", style="bold"))
    console.print(check_line(sys.version_info >= (3, 10), f"Python {platform.python_version()}"))

    try:
        providers = get_providers(cfg.get("providers") or {})
    except ProviderError as e:
        console.print(check_line(False, "Provider configuration", str(e)))
        return

    name = cfg.get("provider") or DEFAULT_PROVIDER
    model = cfg.get("model")
    named = resolve_named_model(model)
    if named is not None:
        name, model = named.provider, named.model
    provider = providers.get(name)
    if provider is None:
        console.print(check_line(False, f"Provider '{name}'", "unknown: see joshu providers"))
        return
    missing = provider.missing_variables()
    if missing:
        console.print(
            check_line(False, f"Provider {name}", f"set {', '.join(missing)} ({provider.base_url})")
        )
        return
    console.print(check_line(True, f"Provider {name}", provider.resolved_base_url()))

    if provider.requires_key:
        source = provider.api_key_env or "api_key in config"
        if provider.api_key_command:
            source += f" or `{provider.api_key_command}`"
        has_key = provider.has_key_source()
        console.print(check_line(has_key, "API key", f"{source} {'set' if has_key else 'missing'}"))
        if not has_key:
            return

    model = model or provider.default_model
    if not model:
        console.print(check_line(False, "Model", "none set: joshu use <model>"))
        return

    if not offline:
        with console.status(f"Checking {model}…"):
            result = check_model(provider, model)
        if not result.ok:
            console.print(check_line(False, f"Model {model}", result.error[:200]))
        elif result.tool_call:
            console.print(
                check_line(
                    True, f"Model {model}", f"answers and calls tools ({result.seconds:.1f}s)"
                )
            )
        else:
            console.print(
                check_line(None, f"Model {model}", "answers but didn't call the test tool")
            )

    for tool, purpose in (
        ("git", "version control"),
        ("rg", "fast search"),
        ("node", "JavaScript checks"),
    ):
        found = shutil.which(tool)
        console.print(check_line(True if found else None, tool, found or f"not found ({purpose})"))

    for language, state in get_lsp_manager().status().items():
        ok = True if state.startswith(("running", "available")) else None
        console.print(check_line(ok, f"Language server ({language})", state))

    untrusted = getattr(cfg, "untrusted_project_config", None)
    if untrusted is not None:
        console.print(check_line(None, "Project config", f"{untrusted} ignored: run joshu trust"))
    managed = dict(getattr(cfg, "layers", [])).get("managed")
    if managed is not None:
        locked = ", ".join(cfg.locked_keys()) or "rules only"
        console.print(check_line(True, "Managed settings", f"{managed} (locked: {locked})"))


def print_ide_result(
    console: Console,
    result: Any,
    *,
    exit_on_error: bool = False,
) -> bool:
    """Render a CommandActionReturn from joshu.commands.ide to ``console``.

    Returns True on non-error results and False on ``ErrorActionReturn`` (or
    raises ``typer.Exit(code=1)`` when ``exit_on_error=True``).
    """
    from joshu.commands.types import ErrorActionReturn, MessageActionReturn

    if isinstance(result, ErrorActionReturn):
        console.print(f"[red]{result.error_message}[/red]")
        if exit_on_error:
            import typer

            raise typer.Exit(code=1)
        return False
    if isinstance(result, MessageActionReturn):
        console.print(result.message)
    return True
