"""Main CLI entry point for Joshu."""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Sequence

if os.name == "nt":
    os.environ.setdefault("FOR_DISABLE_CONSOLE_CTRL_HANDLER", "1")


def _is_version_fast_path(argv: Optional[List[str]] = None) -> bool:
    """Return True when invoked directly as `joshu --version` or `joshu -v`."""
    args = sys.argv if argv is None else argv
    if len(args) != 2 or args[1] not in ("--version", "-v"):
        return False
    prog = args[0].replace("\\", "/").rsplit("/", 1)[-1].lower()
    return prog in ("joshu", "joshu.exe", "cli.py", "__main__.py")


if _is_version_fast_path():
    from joshu import __version__

    print(f"Joshu v{__version__}")
    sys.exit(0)

import typer  # noqa: E402
from rich.console import Console  # noqa: E402

_LAZY_HANDLERS: Dict[str, tuple[str, str]] = {
    "handle_commands_list": ("joshu.ui.cli_handlers.commands", "handle_commands_list"),
    "handle_config": ("joshu.ui.cli_handlers.commands", "handle_config"),
    "handle_examples": ("joshu.ui.cli_handlers.commands", "handle_examples"),
    "handle_history": ("joshu.ui.cli_handlers.commands", "handle_history"),
    "initialize_context": ("joshu.ui.cli_handlers.init", "initialize_context"),
    "setup_logging": ("joshu.ui.cli_handlers.init", "setup_logging"),
    "mcp_add": ("joshu.ui.cli_handlers.mcp_handler", "mcp_add"),
    "mcp_connect": ("joshu.ui.cli_handlers.mcp_handler", "mcp_connect"),
    "mcp_disconnect": ("joshu.ui.cli_handlers.mcp_handler", "mcp_disconnect"),
    "mcp_discover": ("joshu.ui.cli_handlers.mcp_handler", "mcp_discover"),
    "mcp_login": ("joshu.ui.cli_handlers.mcp_handler", "mcp_login"),
    "mcp_logout": ("joshu.ui.cli_handlers.mcp_handler", "mcp_logout"),
    "mcp_list": ("joshu.ui.cli_handlers.mcp_handler", "mcp_list"),
    "mcp_remove": ("joshu.ui.cli_handlers.mcp_handler", "mcp_remove"),
    "mcp_status": ("joshu.ui.cli_handlers.mcp_handler", "mcp_status"),
    "handle_search_command": ("joshu.ui.cli_handlers.search_handler", "handle_search_command"),
}


def _get_handler(name: str) -> Any:
    """Return a CLI handler, honoring patches on this module while staying lazy."""
    existing = globals().get(name)
    if existing is not None:
        return existing
    import importlib

    module_name, attr = _LAZY_HANDLERS[name]
    return getattr(importlib.import_module(module_name), attr)


def __getattr__(name: str) -> Any:
    if name in _LAZY_HANDLERS:
        return _get_handler(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def print_banner(*args: Any, **kwargs: Any) -> Any:
    """Imported only when a banner is printed."""
    from .display import print_banner as _print_banner

    return _print_banner(*args, **kwargs)


def start_interactive_mode(*args: Any, **kwargs: Any) -> Any:
    """Imported only when interactive mode starts (prompt_toolkit is slow to load)."""
    from .interactive import start_interactive_mode as start

    return start(*args, **kwargs)


# Initialize app and console
app = typer.Typer(no_args_is_help=True)
mcp_app = typer.Typer(help="Manage MCP server integrations.")
ide_app = typer.Typer(help="Manage IDE / VS Code companion integration.", no_args_is_help=True)
app.add_typer(mcp_app, name="mcp")
app.add_typer(ide_app, name="ide")

from .cli_jobs import jobs_app  # noqa: E402
from .cli_models import models_app, providers_app, use  # noqa: E402
from .cli_plugins import plugin_app  # noqa: E402
from .cli_skills import skills_app  # noqa: E402

app.add_typer(providers_app, name="providers")
app.add_typer(models_app, name="models")
app.add_typer(skills_app, name="skills")
app.add_typer(plugin_app, name="plugin")
app.add_typer(jobs_app, name="jobs")
app.command(name="use")(use)
console = Console()

# Global state
_current_model: Optional[str] = None
context_provider = None


def version_callback(value: bool) -> None:
    """Version callback."""
    if value:
        from joshu import __version__

        console.print(f"Joshu v{__version__}")
        raise typer.Exit()


BANNER_COMMANDS = {"interactive", "explain"}


@app.callback()
def main_callback(
    ctx: typer.Context,
    version: Optional[bool] = typer.Option(
        None,
        "--version",
        "-v",
        callback=version_callback,
        is_eager=True,
        help="Show version and exit.",
    ),
) -> None:
    """Joshu - Natural language meets your terminal."""
    global context_provider, _current_model

    config_manager, context_provider, _current_model = _get_handler("initialize_context")(
        with_context=False
    )
    # Only commands that start a conversation show the banner; `run` prints it
    # itself (headless runs print only the result), and commands like
    # `models` or `config` print just their output
    if ctx.invoked_subcommand in BANNER_COMMANDS:
        print_banner(_current_model)


def run_stream_json(
    prompt: Optional[str],
    model: Optional[str],
    provider: Optional[str],
    permission_mode: Optional[str],
    input_format: str,
    resume: Optional[str],
    continue_last: bool,
    images: Sequence[str] = (),
    agent_options: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    fork_session: bool = False,
) -> int:
    """
    Run requests and print events as JSON lines (see joshu.sdk for the event types).

    With input_format "stream-json", requests are read from stdin, one JSON
    object per line ({"type": "user", "content": "..."}); otherwise `prompt`
    is the single request.
    """
    import json

    from joshu.core.config import get_config_manager
    from joshu.core.llm_client import LLMError
    from joshu.core.sessions import SessionError
    from joshu.sdk import Session

    def emit(event: Dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        sys.stdout.flush()

    if input_format not in ("text", "stream-json"):
        emit({"type": "error", "message": f"Unknown input format '{input_format}'"})
        return 2
    if input_format != "stream-json" and not prompt:
        emit(
            {"type": "error", "message": "A prompt is required (or use --input-format stream-json)"}
        )
        return 2

    config = get_config_manager()
    try:
        session = Session(
            model=model,
            provider=provider,
            permission_mode=permission_mode or config.get("permission_mode", "default"),
            on_event=emit,
            load_mcp=True,
            persist=config.get("save_sessions", True),
            resume=resume or ("last" if continue_last else None),
            **(agent_options or {}),
        )
    except (LLMError, SessionError, ValueError) as e:
        emit({"type": "error", "message": str(e)})
        return 1
    if fork_session and (resume or continue_last):
        session.agent.fork()
    if session_id:
        session.agent.session_id = session_id

    emit(
        {
            "type": "system",
            "session_id": session.session_id,
            "model": getattr(session.agent.client, "model", None),
            "cwd": str(session.cwd),
            "tools": [spec.name for spec in session.agent.tool_specs()],
        }
    )

    def requests():
        if input_format != "stream-json":
            yield prompt
            return
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                yield line  # plain text line
                continue
            if isinstance(message, str):
                yield message
            elif isinstance(message, dict):
                content = message.get("content", message.get("prompt", ""))
                if isinstance(content, list):  # [{"type": "text", "text": ...}, ...]
                    content = " ".join(
                        part.get("text", "") for part in content if isinstance(part, dict)
                    )
                if str(content).strip():
                    yield str(content)

    code = 0
    try:
        for index, request in enumerate(requests()):
            try:
                session.send(request, images=images if index == 0 else ())
            except LLMError as e:
                emit({"type": "error", "message": str(e)})
                code = 1
    except KeyboardInterrupt:
        emit({"type": "error", "message": "interrupted"})
        code = 130
    finally:
        session.close()
    return code


def execute_agent_prompt(
    prompt: str,
    model: Optional[str],
    permission_mode: Optional[str],
    headless: bool,
    output_format: str,
    sandbox: bool,
    provider: Optional[str] = None,
    resume: Optional[str] = None,
    continue_last: bool = False,
    images: Sequence[str] = (),
    agent_options: Optional[Dict[str, Any]] = None,
    session_id: Optional[str] = None,
    fork_session: bool = False,
    output_schema: Optional[Dict[str, Any]] = None,
) -> int:
    """
    Run a prompt through the tool-using agent.

    Args:
        output_schema: JSON Schema the final answer must match (--output-schema)

    Returns:
        Exit code: 0 on success, 1 on model/config errors or an answer that
        doesn't match output_schema, 130 when interrupted.
    """
    import json

    from joshu.core.llm_client import LLMError
    from joshu.core.permissions import PermissionMode

    from .agent_ui import create_console_agent

    try:
        mode = PermissionMode.from_string(permission_mode) if permission_mode else None
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        return 2

    # Approvals need a person at the terminal
    can_ask = not headless and sys.stdin.isatty()
    agent = None
    ui = None
    try:
        agent, ui = create_console_agent(
            model=model,
            provider=provider,
            mode=mode,
            sandbox=sandbox,
            interactive=can_ask,
            quiet=headless,
            agent_options=agent_options,
        )
        if not _restore_session(agent, resume, continue_last):
            return 1
        if fork_session and (resume or continue_last):
            agent.fork()  # a copy of the conversation: the saved one stays as it was
        if session_id:
            agent.session_id = session_id
        if prompt.startswith("/"):
            from joshu.core.custom_commands import expand_slash_command

            expanded = expand_slash_command(prompt, agent.permissions)
            if expanded is None:
                Console(stderr=True).print(
                    f"[red]Unknown command {prompt.split()[0]}.[/red] "
                    "Custom commands live in .joshu/commands/ or ~/.joshu/commands/."
                )
                return 2
            prompt = expanded

        from pathlib import Path

        from joshu.core.file_refs import attach_file_refs
        from joshu.core.images import ImageError, find_image_refs, image_part
        from joshu.mcp.extras import with_resources

        prompt, referenced = find_image_refs(prompt)
        prompt = with_resources(prompt)
        prompt, _files = attach_file_refs(prompt)
        attached = [Path(p).expanduser() for p in images] + referenced
        try:
            for path in attached:
                image_part(path)  # validate before calling the model
        except ImageError as e:
            Console(stderr=True).print(f"[red]{e}[/red]")
            return 2
        ui.begin_request()
        structured: Any = None
        schema_errors: List[str] = []
        if output_schema is not None:
            from joshu.core.structured_output import (
                parse_structured,
                repair_instruction,
                schema_instruction,
            )

            prompt = f"{prompt}\n\n{schema_instruction(output_schema)}"
        response = agent.run(prompt, images=attached)
        if output_schema is not None:
            structured, schema_errors = parse_structured(response.text, output_schema)
            if schema_errors:
                response = agent.run(repair_instruction(schema_errors))
                structured, schema_errors = parse_structured(response.text, output_schema)
    except LLMError as e:
        Console(stderr=True).print(f"[red]Model error:[/red] {e}")
        return 1
    except KeyboardInterrupt:
        Console(stderr=True).print("\nInterrupted.")
        return 130
    finally:
        if ui is not None:
            ui.end_request()
        if agent is not None:
            agent.end_session()

    if schema_errors:
        listed = "\n".join(f"  {e}" for e in schema_errors[:10])
        Console(stderr=True).print(
            f"[red]The final answer doesn't match the output schema:[/red]\n{listed}"
        )
    if output_format == "json":
        payload = {"result": response.text, **response.metadata}
        if output_schema is not None:
            payload["structured_output"] = None if schema_errors else structured
        print(json.dumps(payload, ensure_ascii=False))
    elif output_schema is not None and not schema_errors:
        print(json.dumps(structured, ensure_ascii=False, indent=2))
    elif headless:
        print(response.text)
    else:
        ui.print_footer(response)
    return 1 if schema_errors else 0


def _restore_session(agent, resume: Optional[str], continue_last: bool) -> bool:
    """
    Load a saved conversation into the agent, if one was requested.

    Returns False (after printing why) when the requested session can't be loaded.
    """
    from joshu.core.sessions import SessionError, latest_session, load_session

    err = Console(stderr=True)
    if resume:
        try:
            agent.restore(load_session(resume))
        except SessionError as e:
            err.print(f"[red]{e}[/red]")
            return False
    elif continue_last:
        latest = latest_session(agent.cwd)
        if latest is None:
            err.print("[yellow]No previous session in this directory; starting a new one.[/yellow]")
        else:
            agent.restore(load_session(latest.id))
    return True


@app.command()
def trace(
    session: Optional[str] = typer.Argument(
        None, help="Session id (or a unique prefix); default: the latest one here"
    ),
    as_json: bool = typer.Option(False, "--json", help="One JSON object per line"),
    limit: int = typer.Option(200, "--limit", "-n", help="Entries to show (newest)"),
) -> None:
    """Timeline of a session: each model call and tool run, how long it took."""
    import json as json_module
    from pathlib import Path

    from joshu.core.sessions import SessionError, latest_session, load_session
    from joshu.core.trace import render

    if session is None:
        latest = latest_session(Path.cwd())
        if latest is None:
            console.print("[yellow]No saved sessions in this directory.[/yellow]")
            raise typer.Exit(code=1)
        session = latest.id
    try:
        data = load_session(session)
    except SessionError as e:
        console.print(f"[red]{e}[/red]")
        raise typer.Exit(code=1)
    entries = data.get("trace") or []
    if as_json:
        for entry in entries:
            print(json_module.dumps(entry))
        return
    if not entries:
        console.print("This session has no trace (saved before tracing existed).")
        return
    print(render(entries, limit))


@app.command()
def sessions(
    all_dirs: bool = typer.Option(
        False, "--all", "-a", help="Show sessions from every directory, not just this one."
    ),
    limit: int = typer.Option(20, "--limit", "-n", help="Number of sessions to show."),
    search: Optional[str] = typer.Option(
        None, "--search", "-s", help="Only sessions whose title or messages contain these words."
    ),
) -> None:
    """List saved agent sessions (resume one with `joshu run --resume <id>`)."""
    from pathlib import Path

    from rich.table import Table

    from joshu.core.sessions import list_sessions, search_sessions

    where_dir = None if all_dirs else Path.cwd()
    snippets: Dict[str, str] = {}
    if search:
        matches = search_sessions(search, where_dir, limit=limit)
        infos = [m.info for m in matches]
        snippets = {m.info.id: m.snippet for m in matches}
    else:
        infos = list_sessions(where_dir, limit=limit)
    if not infos:
        what = f" mentioning '{search}'" if search else ""
        where = "" if all_dirs else " in this directory (try --all)"
        console.print(f"[yellow]No saved sessions{what}{where}.[/yellow]")
        return

    table = Table(title=f"Saved sessions mentioning '{search}'" if search else "Saved sessions")
    table.add_column("Id", no_wrap=True)  # copied to resume: never split
    table.add_column("Updated")
    table.add_column("Messages", justify="right")
    table.add_column("First request")
    if search:
        table.add_column("Found")
    if all_dirs:
        table.add_column("Directory")
    for info in infos:
        row = [info.id, info.updated_at.replace("T", " "), str(info.message_count), info.title]
        if search:
            row.append(snippets.get(info.id, ""))
        if all_dirs:
            row.append(info.cwd)
        table.add_row(*row)
    console.print(table)
    console.print(
        '[dim]Resume: joshu run --resume <id> "..."  or  joshu interactive --resume <id>[/dim]'
    )


@app.command()
def update(
    check: bool = typer.Option(False, "--check", help="Only say whether a newer version exists."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Upgrade without asking."),
) -> None:
    """Upgrade Joshu to the latest release (the way it was installed)."""
    import subprocess

    from joshu.core.updates import (
        check_for_update,
        current_version,
        install_kind,
        upgrade_command,
    )

    latest = check_for_update(force=True)
    if latest is None:
        console.print(f"Joshu {current_version()} is the latest release (or none was found).")
        return
    console.print(f"Joshu {latest} is available (you have {current_version()}).")
    if check:
        return
    command = upgrade_command()
    if command is None:
        console.print("This is a source checkout (installed with pip install -e). Update it with:")
        console.print("  git pull", highlight=False)
        console.print("  pip install -e .", highlight=False)
        return
    shown = " ".join(command)
    if not yes and not typer.confirm(f"Run {shown}?", default=True):
        return
    try:
        result = subprocess.run(command)
    except OSError as e:
        console.print(f"[red]Could not run {command[0]} ({install_kind()} install): {e}[/red]")
        raise typer.Exit(1)
    raise typer.Exit(result.returncode)


@app.command()
def status() -> None:
    """Show Joshu version, provider, model, mode, and loaded configuration."""
    from pathlib import Path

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

    config = get_config_manager()
    theme = current_theme()
    rows = [
        ("Version", f"Joshu v{__version__}"),
        ("Provider", str(config.get("provider") or DEFAULT_PROVIDER)),
        ("Model", str(config.get("model") or "-")),
        ("Mode", str(config.get("permission_mode") or "default").replace("_", " ")),
        ("Theme", theme.name),
    ]
    files = [str(p) for p in instruction_files(Path.cwd())]
    rows.append(("Instructions", "\n".join(files) if files else "none (run /init)"))
    rows.append(
        (
            "Memory",
            f"{len(list_memories('project'))} project, {len(list_memories('user'))} user",
        )
    )
    rows.append(("Skills", str(len(discover_skills()))))
    layers = getattr(config, "layers", []) or []
    rows.append(("Config", "\n".join(f"{name}: {path}" for name, path in layers) or "-"))

    table = Table.grid(padding=(0, 2))
    table.add_column(style="dim", no_wrap=True)
    table.add_column()
    for key, value in rows:
        table.add_row(Text(key), Text(str(value)))
    console.print(Panel(table, title=f"{GLYPH} Joshu status", border_style=style(theme.accent)))


@app.command()
def doctor(
    offline: bool = typer.Option(False, "--offline", help="Skip live model connectivity check."),
) -> None:
    """Check Python, provider, API key, model, tools, and configuration."""
    import platform
    import shutil

    from rich.text import Text

    from joshu.core.config import get_config_manager
    from joshu.core.lsp import get_lsp_manager
    from joshu.core.model_catalog import check_model, resolve_named_model
    from joshu.core.providers import DEFAULT_PROVIDER, ProviderError, get_providers
    from joshu.ui.theme import GLYPH, current_theme, style

    def _check(ok: Optional[bool], text: str, detail: str = "") -> Text:
        theme = current_theme()
        if ok is True:
            mark, color = "✓", theme.success
        elif ok is False:
            mark, color = "✗", theme.error
        else:
            mark, color = "!", theme.warning
        line = Text.assemble((f"  {mark} ", style(color, "bold")), text)
        if detail:
            line.append(f"  {detail}", style="dim")
        return line

    config = get_config_manager()
    console.print(Text(f"{GLYPH} Checking your setup", style="bold"))
    console.print(_check(sys.version_info >= (3, 10), f"Python {platform.python_version()}"))

    try:
        providers = get_providers(config.get("providers") or {})
    except ProviderError as e:
        console.print(_check(False, "Provider configuration", str(e)))
        return

    name = config.get("provider") or DEFAULT_PROVIDER
    model = config.get("model")
    named = resolve_named_model(model)
    if named is not None:
        name, model = named.provider, named.model
    provider = providers.get(name)
    if provider is None:
        console.print(_check(False, f"Provider '{name}'", "unknown: see joshu providers"))
        return
    missing = provider.missing_variables()
    if missing:
        console.print(
            _check(False, f"Provider {name}", f"set {', '.join(missing)} ({provider.base_url})")
        )
        return
    console.print(_check(True, f"Provider {name}", provider.resolved_base_url()))

    if provider.requires_key:
        source = provider.api_key_env or "api_key in config"
        if provider.api_key_command:
            source += f" or `{provider.api_key_command}`"
        has_key = provider.has_key_source()
        console.print(_check(has_key, "API key", f"{source} {'set' if has_key else 'missing'}"))
        if not has_key:
            return

    model = model or provider.default_model
    if not model:
        console.print(_check(False, "Model", "none set: joshu use <model>"))
        return

    if not offline:
        with console.status(f"Checking {model}…"):
            result = check_model(provider, model)
        if not result.ok:
            console.print(_check(False, f"Model {model}", result.error[:200]))
        elif result.tool_call:
            console.print(
                _check(True, f"Model {model}", f"answers and calls tools ({result.seconds:.1f}s)")
            )
        else:
            console.print(_check(None, f"Model {model}", "answers but didn't call the test tool"))

    for tool, purpose in (
        ("git", "version control"),
        ("rg", "fast search"),
        ("node", "JavaScript checks"),
    ):
        found = shutil.which(tool)
        console.print(_check(True if found else None, tool, found or f"not found ({purpose})"))

    for language, state in get_lsp_manager().status().items():
        ok = True if state.startswith(("running", "available")) else None
        console.print(_check(ok, f"Language server ({language})", state))

    untrusted = getattr(config, "untrusted_project_config", None)
    if untrusted is not None:
        console.print(_check(None, "Project config", f"{untrusted} ignored: run joshu trust"))
    managed = dict(getattr(config, "layers", [])).get("managed")
    if managed is not None:
        locked = ", ".join(config.locked_keys()) or "rules only"
        console.print(_check(True, "Managed settings", f"{managed} (locked: {locked})"))


@app.command()
def config(
    list_config: bool = typer.Option(False, "--list", "-l", help="List all configuration options."),
    get: Optional[str] = typer.Option(
        None, "--get", "-g", help="Get a specific configuration value."
    ),
    set: Optional[str] = typer.Option(
        None, "--set", "-s", help="Set a configuration value (format: key=value)."
    ),
    reset: bool = typer.Option(False, "--reset", "-r", help="Reset configuration to defaults."),
    edit: bool = typer.Option(False, "--edit", "-e", help="Open configuration file in editor."),
) -> None:
    """Manage Joshu configuration."""
    _get_handler("handle_config")(list_config, get, set, reset, edit)


def _use_provider(provider: str, model: Optional[str]) -> str:
    """
    Switch provider for this process (the config file is not changed).

    Returns the model to use: the given one, else the provider's default.
    Exits with an error for an unknown provider or one without a default model.
    """
    from joshu.core.config import get_config_manager
    from joshu.core.providers import ProviderError, get_providers

    config_manager = get_config_manager()
    try:
        providers = get_providers(config_manager.get("providers") or {})
    except ProviderError as e:
        console.print(f"[red]Invalid provider configuration: {e}[/red]")
        raise typer.Exit(code=2)

    if provider not in providers:
        console.print(
            f"[red]Unknown provider '{provider}'.[/red] Run `joshu providers` to list them."
        )
        raise typer.Exit(code=2)

    model = model or providers[provider].default_model
    if not model:
        console.print(f"[red]Provider '{provider}' has no default model; pass --model.[/red]")
        raise typer.Exit(code=2)

    config_manager.set("provider", provider)
    config_manager.set("model", model)
    return model


@app.command()
def interactive(
    model: str = typer.Option(None, "--model", "-m", help="LLM model to use."),
    sandbox: bool = typer.Option(
        None,
        "--sandbox",
        "-s",
        help="Enable sandbox mode for testing (blocks all destructive commands).",
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Enable verbose output (show debug logs)."
    ),
    provider: Optional[str] = typer.Option(
        None,
        "--provider",
        help="Model provider (see `joshu providers`); overrides the config for this run.",
    ),
    resume: Optional[str] = typer.Option(
        None, "--resume", help="Continue a saved session by id (see `joshu sessions`)."
    ),
    continue_last: bool = typer.Option(
        False, "--continue", "-c", help="Continue the most recent session in this directory."
    ),
) -> None:
    """Start interactive chat mode directly."""
    _start_interactive(model, sandbox, verbose, provider, resume, continue_last)


def _start_interactive(
    model: Optional[str],
    sandbox: Optional[bool],
    verbose: bool,
    provider: Optional[str],
    resume: Optional[str] = None,
    continue_last: bool = False,
) -> None:
    """Start the interactive REPL with CLI overrides applied."""
    global _current_model

    from joshu.core.config import get_config_manager

    config_manager = get_config_manager()

    if provider:
        model = _use_provider(provider, model)
    if model is None:
        model = config_manager.get("model")
    _current_model = model

    if sandbox is None:
        sandbox = config_manager.get("sandbox_enabled", True)

    _get_handler("setup_logging")(verbose)
    start_interactive_mode(
        model, sandbox, verbose=verbose, resume=resume, continue_last=continue_last
    )


@app.command()
def run(
    prompt: Optional[str] = typer.Argument(None, help="Instruction or task to execute."),
    interactive: bool = typer.Option(
        False, "--interactive", "-i", help="Start interactive chat mode."
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Run tools without asking (bypass mode); commands flagged unsafe still ask.",
    ),
    model: str = typer.Option(None, "--model", "-m", help="LLM model to use."),
    sandbox: bool = typer.Option(
        None,
        "--sandbox",
        "-s",
        help="Enable sandbox mode for testing (blocks all destructive commands).",
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="Enable verbose output (show debug logs)."
    ),
    permission_mode: Optional[str] = typer.Option(
        None,
        "--permission-mode",
        help="Agent permissions: default, accept_edits, auto (a model reviews risky actions), "
        "plan (read-only) or bypass.",
    ),
    print_mode: bool = typer.Option(
        False,
        "--print",
        "-p",
        help="Headless: print only the final answer; tools needing approval are denied.",
    ),
    output_format: str = typer.Option(
        "text",
        "--output-format",
        help="text, json, or stream-json (one JSON event per line as it happens); "
        "json and stream-json imply --print.",
    ),
    input_format: str = typer.Option(
        "text",
        "--input-format",
        help="text, or stream-json: read requests from stdin, one JSON line each "
        '({"type": "user", "content": "..."}), in one conversation.',
    ),
    provider: Optional[str] = typer.Option(
        None,
        "--provider",
        help="Model provider (see `joshu providers`); overrides the config for this run.",
    ),
    resume: Optional[str] = typer.Option(
        None, "--resume", help="Continue a saved session by id (see `joshu sessions`)."
    ),
    continue_last: bool = typer.Option(
        False, "--continue", "-c", help="Continue the most recent session in this directory."
    ),
    image: Optional[List[str]] = typer.Option(
        None,
        "--image",
        help="Attach an image (repeatable). @path/to/image.png in the prompt works too.",
    ),
    max_budget_usd: Optional[float] = typer.Option(
        None,
        "--max-budget-usd",
        help="Stop when the session has cost this much (models without a known price count as free).",
    ),
    max_request_tokens: Optional[int] = typer.Option(
        None, "--max-request-tokens", help="Stop a request after it has used this many tokens."
    ),
    effort: Optional[str] = typer.Option(
        None,
        "--effort",
        help="Reasoning effort for this run: low, medium, high, xhigh or max.",
    ),
    output_schema: Optional[str] = typer.Option(
        None,
        "--output-schema",
        "--json-schema",
        help="JSON Schema (file or inline JSON) the final answer must match; the JSON is "
        "printed (or put in structured_output with --output-format json). Exit code 1 "
        "when the answer still doesn't match after one retry.",
    ),
    background: bool = typer.Option(
        False,
        "--background",
        "-b",
        help="Run it as a background job in its own worktree; returns at once (see `joshu jobs`).",
    ),
    system_prompt: Optional[str] = typer.Option(
        None, "--system-prompt", help="Replace the system prompt for this run."
    ),
    append_system_prompt: Optional[str] = typer.Option(
        None, "--append-system-prompt", help="Add instructions at the end of the system prompt."
    ),
    allowed_tools: Optional[List[str]] = typer.Option(
        None,
        "--allowed-tools",
        "--allowedTools",
        help="Tools that run without asking, as permission rules (repeatable, or comma-separated): "
        "read_file, run_shell_command(git log*); Claude Code's names work too: Bash(git log:*).",
    ),
    disallowed_tools: Optional[List[str]] = typer.Option(
        None,
        "--disallowed-tools",
        "--disallowedTools",
        help="Tools that are refused (same form); a bare name isn't offered at all.",
    ),
    add_dir: Optional[List[str]] = typer.Option(
        None, "--add-dir", help="Let the file tools work in this directory too (repeatable)."
    ),
    max_turns: Optional[int] = typer.Option(
        None, "--max-turns", help="Stop the request after this many model turns."
    ),
    mcp_config: Optional[List[str]] = typer.Option(
        None,
        "--mcp-config",
        help='MCP servers from a JSON file ({"mcpServers": {...}}, as in .mcp.json); repeatable.',
    ),
    settings: Optional[str] = typer.Option(
        None,
        "--settings",
        help="Settings for this run only: a JSON object, or a JSON / YAML file.",
    ),
    session_id: Optional[str] = typer.Option(
        None, "--session-id", help="Id for the new conversation (saved under it)."
    ),
    fork_session: bool = typer.Option(
        False,
        "--fork-session",
        help="With --resume / --continue: continue in a copy; the saved conversation stays as it was.",
    ),
) -> None:
    """Run a task with the agent, or start interactive mode."""
    from .run_options import RunOptionError, apply_run_options, check_session_id

    try:
        apply_run_options(
            allowed_tools or [], disallowed_tools or [], add_dir or [], mcp_config or [], settings
        )
        if session_id:
            check_session_id(session_id, bool(resume or continue_last), fork_session)
        if max_turns is not None and max_turns < 1:
            raise RunOptionError("--max-turns must be at least 1")
    except RunOptionError as e:
        Console(stderr=True).print(f"[red]{e}[/red]")
        raise typer.Exit(code=2)
    agent_options: Dict[str, Any] = {
        key: value
        for key, value in (
            ("system_prompt", system_prompt),
            ("append_system_prompt", append_system_prompt),
            ("max_turns", max_turns),
        )
        if value is not None
    }
    if background:
        from pathlib import Path as _Path

        from .cli_jobs import JobCommands

        ok = JobCommands(console).start(
            prompt or "",
            _Path.cwd(),
            permission_mode or ("bypass" if yes else None),
            model,
            provider,
        )
        raise typer.Exit(code=0 if ok else 1)
    if max_budget_usd is not None or max_request_tokens is not None:
        from joshu.core.config import get_config_manager

        limits = get_config_manager()
        if max_budget_usd is not None:
            limits.set("max_budget_usd", float(max_budget_usd))
        if max_request_tokens is not None:
            limits.set("max_request_tokens", int(max_request_tokens))
    if effort is not None:
        from joshu.core.config import get_config_manager

        if not get_config_manager().set("effort", effort):
            console.print(
                f"[red]Unknown effort '{effort}'. Use low, medium, high, xhigh or max.[/red]"
            )
            raise typer.Exit(code=2)
    streaming = "stream-json" in (output_format, input_format)
    headless = print_mode or output_format in ("json", "stream-json") or streaming
    schema: Optional[Dict[str, Any]] = None
    if output_schema is not None:
        from joshu.core.structured_output import SchemaError, load_schema

        if streaming or interactive:
            console.print("[red]--output-schema works with text or json output only.[/red]")
            raise typer.Exit(code=2)
        try:
            schema = load_schema(output_schema)
        except SchemaError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(code=2)
        headless = True
    if not headless:
        print_banner(_current_model)

    if interactive:
        _start_interactive(model, sandbox, verbose, provider, resume, continue_last)
        return

    if streaming:
        _get_handler("setup_logging")(verbose)
        raise typer.Exit(
            code=run_stream_json(
                prompt,
                model=model,
                provider=provider,
                permission_mode=permission_mode or ("bypass" if yes else None),
                input_format=input_format,
                resume=resume,
                continue_last=continue_last,
                images=image or [],
                agent_options=agent_options,
                session_id=session_id,
                fork_session=fork_session,
            )
        )

    if not prompt:
        console.print("[red]Error: Prompt is required for non-interactive mode.[/red]")
        console.print("[dim]Use --interactive or -i for interactive mode without a prompt.[/dim]")
        raise typer.Exit(code=1)

    if output_format not in ("text", "json"):
        console.print(f"[red]Unknown output format '{output_format}'. Use text or json.[/red]")
        raise typer.Exit(code=2)

    from joshu.core.config import get_config_manager

    config_manager = get_config_manager()
    if sandbox is None:
        sandbox = config_manager.get("sandbox_enabled", True)
    if yes and permission_mode is None:
        permission_mode = "bypass"

    _get_handler("setup_logging")(verbose)
    exit_code = execute_agent_prompt(
        prompt,
        model=model,
        permission_mode=permission_mode,
        headless=headless,
        output_format=output_format,
        sandbox=sandbox,
        provider=provider,
        resume=resume,
        continue_last=continue_last,
        images=image or [],
        agent_options=agent_options,
        session_id=session_id,
        fork_session=fork_session,
        output_schema=schema,
    )
    raise typer.Exit(code=exit_code)


@app.command()
def history(
    limit: int = typer.Option(10, "--limit", "-n", help="Number of history entries to show."),
) -> None:
    """Show command execution history."""
    global context_provider
    if context_provider is None:
        from joshu.core.context_provider import ContextProvider

        context_provider = ContextProvider()
    _get_handler("handle_history")(limit, context_provider)


@app.command()
def examples() -> None:
    """Show usage examples for Joshu."""
    _get_handler("handle_examples")()


@app.command()
def commands(
    category: str = typer.Argument(
        None, help="Category of commands to show (e.g., file, system, network)"
    ),
) -> None:
    """Show available command categories and examples."""
    _get_handler("handle_commands_list")(category)


@app.command()
def explain(command: str = typer.Argument(..., help="Command or topic to explain")) -> None:
    """Explain a command or topic (read-only: nothing is run or changed)."""
    from joshu.core.config import get_config_manager

    exit_code = execute_agent_prompt(
        "Explain this command or topic clearly and concisely. If it is a shell command, "
        f"say what each part does and any risks: {command}",
        model=None,
        permission_mode="plan",
        headless=False,
        output_format="text",
        sandbox=get_config_manager().get("sandbox_enabled", True),
    )
    raise typer.Exit(code=exit_code)


@app.command()
def trust(
    path: Optional[str] = typer.Argument(None, help="Project directory (default: here)."),
    remove: bool = typer.Option(False, "--remove", help="Stop trusting the project."),
    list_trusted: bool = typer.Option(False, "--list", help="List trusted projects."),
) -> None:
    """Let a project's .joshu/config.yaml apply (it can run commands, so it needs trust)."""
    from pathlib import Path

    import yaml

    from joshu.core.config import PROJECT_CONFIG, get_config_manager

    config_manager = get_config_manager()
    if list_trusted:
        trusted = config_manager.get("trusted_projects") or []
        if not trusted:
            console.print("No trusted projects.")
        for project in trusted:
            console.print(f"  {project}")
        return

    directory = Path(path).expanduser().resolve() if path else Path.cwd().resolve()
    if remove:
        if config_manager.untrust_project(directory):
            config_manager.save_config()
            console.print(f"No longer trusted: {directory}")
        else:
            console.print(f"Not in the trusted list: {directory}")
        return

    project_config = directory / PROJECT_CONFIG
    if project_config.is_file():
        try:
            data = yaml.safe_load(project_config.read_text(encoding="utf-8")) or {}
        except Exception as e:
            console.print(f"[red]Can't read {project_config}: {e}[/red]")
            raise typer.Exit(code=1)
        keys = sorted(data) if isinstance(data, dict) else []
        console.print(f"{project_config} sets: {', '.join(keys) or '(nothing)'}")
        risky = [
            k
            for k in keys
            if k
            in (
                "hooks",
                "diagnostics",
                "providers",
                "shell_sandbox",
                "permission_mode",
                "permissions",
                "mcp_servers",
            )
        ]
        if risky:
            console.print(
                f"[yellow]Review these before trusting: {', '.join(risky)} "
                "(they can run commands or change what the agent may do)[/yellow]"
            )
    else:
        console.print(
            f"[dim]{project_config} doesn't exist yet; trusting the directory anyway.[/dim]"
        )

    config_manager.trust_project(directory)
    config_manager.save_config()
    console.print(f"Trusted: {directory}")


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host", help="Address to listen on."),
    port: int = typer.Option(8080, "--port", help="Port to listen on."),
) -> None:
    """Run the A2A server so other agents and tools can give Joshu tasks over HTTP."""
    import os
    import secrets

    try:
        from joshu.a2a.server import run_server
    except ImportError:
        console.print("[red]The A2A server needs extra packages:[/red] pip install -e .[a2a]")
        raise typer.Exit(code=1)

    if not os.getenv("JOSHU_A2A_TOKEN"):
        os.environ["JOSHU_A2A_TOKEN"] = secrets.token_urlsafe(24)
    console.print(f"A2A server on http://{host}:{port}")
    console.print(
        f"Send this header with every request: Authorization: Bearer {os.environ['JOSHU_A2A_TOKEN']}"
    )
    if host not in ("127.0.0.1", "localhost", "::1"):
        console.print(
            "[yellow]Listening beyond this machine: anyone with the token can run tasks "
            "that edit files and run commands here.[/yellow]"
        )
    run_server(host, port)


@app.command()
def search(
    query: str = typer.Argument(..., help="Search query"),
    max_results: int = typer.Option(
        None, "--max-results", "-n", help="Maximum number of results to show"
    ),
) -> None:
    """Search the web for information."""
    _get_handler("handle_search_command")(query, max_results)


# MCP Subcommands
@mcp_app.command("list")
def mcp_list_cmd() -> None:
    """List all configured MCP servers and their status."""
    _get_handler("mcp_list")()


@mcp_app.command("add")
def mcp_add_cmd(
    name: str = typer.Argument(..., help="Unique name for the server"),
    command: Optional[str] = typer.Option(
        None, "--command", "-c", help="Command to run (for stdio transport)"
    ),
    url: Optional[str] = typer.Option(
        None, "--url", "-u", help="URL to connect (for http transport)"
    ),
    args: Optional[str] = typer.Option(
        None, "--args", "-a", help="Space-separated command arguments"
    ),
    transport: str = typer.Option(
        "stdio", "--transport", "-t", help="Transport type (stdio, http)"
    ),
    disabled: bool = typer.Option(False, "--disabled", help="Add server as disabled"),
) -> None:
    """Add a new MCP server configuration."""
    _get_handler("mcp_add")(name, command, url, args, transport, not disabled)


@mcp_app.command("remove")
def mcp_remove_cmd(
    name: str = typer.Argument(..., help="Name of the server to remove"),
    force: bool = typer.Option(False, "--force", "-f", help="Skip confirmation prompt"),
) -> None:
    """Remove an MCP server configuration."""
    _get_handler("mcp_remove")(name, force)


@mcp_app.command("status")
def mcp_status_cmd(
    name: Optional[str] = typer.Argument(None, help="Specific server name"),
) -> None:
    """Show detailed status of MCP servers."""
    _get_handler("mcp_status")(name)


@mcp_app.command("connect")
def mcp_connect_cmd(
    name: Optional[str] = typer.Argument(None, help="Server name, or all if not specified"),
) -> None:
    """Connect to MCP server(s)."""
    _get_handler("mcp_connect")(name)


@mcp_app.command("disconnect")
def mcp_disconnect_cmd(
    name: Optional[str] = typer.Argument(None, help="Server name, or all if not specified"),
) -> None:
    """Disconnect from MCP server(s)."""
    _get_handler("mcp_disconnect")(name)


@mcp_app.command("discover")
def mcp_discover_cmd() -> None:
    """Discover and list tools from all connected MCP servers."""
    _get_handler("mcp_discover")()


@mcp_app.command("login")
def mcp_login_cmd(
    name: str = typer.Argument(..., help="Server name"),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the login URL instead of opening a browser"
    ),
) -> None:
    """Log in to a remote MCP server with OAuth (opens the browser)."""
    _get_handler("mcp_login")(name, not no_browser)


@mcp_app.command("logout")
def mcp_logout_cmd(name: str = typer.Argument(..., help="Server name")) -> None:
    """Forget the OAuth tokens saved for a server."""
    _get_handler("mcp_logout")(name)


def _print_ide_result(result: Any) -> None:
    """Render a CommandActionReturn from joshu.commands.ide to the console."""
    from joshu.commands.types import ErrorActionReturn, MessageActionReturn

    if isinstance(result, ErrorActionReturn):
        console.print(f"[red]{result.error_message}[/red]")
        raise typer.Exit(code=1)
    if isinstance(result, MessageActionReturn):
        console.print(result.message)


# IDE Subcommands
@ide_app.command("status")
def ide_status_cmd() -> None:
    """Show IDE server connection status."""
    from joshu.commands.ide import ide_status

    _print_ide_result(ide_status())


@ide_app.command("context")
def ide_context_cmd() -> None:
    """Display current IDE editor context."""
    from joshu.commands.ide import ide_context

    _print_ide_result(ide_context())


@ide_app.command("enable")
def ide_enable_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
) -> None:
    """Enable IDE integration and start the local IDE server."""
    from joshu.commands.ide import ide_enable

    _print_ide_result(ide_enable(workspace_path=workspace))


@ide_app.command("disable")
def ide_disable_cmd() -> None:
    """Disable IDE integration and stop the local IDE server."""
    from joshu.commands.ide import ide_disable

    _print_ide_result(ide_disable())


@ide_app.command("install")
def ide_install_cmd() -> None:
    """Install the Joshu VS Code companion extension."""
    from joshu.commands.ide import ide_install

    _print_ide_result(ide_install())


@ide_app.command("start")
def ide_start_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Host address to bind."),
    port: int = typer.Option(0, "--port", help="Port to listen on (0 for dynamic)."),
) -> None:
    """Start the local IDE server."""
    from joshu.commands.ide import ide_start

    _print_ide_result(ide_start(workspace_path=workspace, host=host, port=port))


@ide_app.command("serve")
def ide_serve_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Host address to bind."),
    port: int = typer.Option(0, "--port", help="Port to listen on (0 for dynamic)."),
) -> None:
    """Run the local IDE server in the foreground until interrupted."""
    import asyncio
    import os
    import threading

    from joshu.ide.server import get_ide_server

    server = get_ide_server()
    server.config.workspace_path = workspace or os.getcwd()
    server.config.host = host
    server.config.port = port

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        bound_port = loop.run_until_complete(server.start())
        console.print(
            f"IDE server listening on http://{host}:{bound_port} "
            f"(workspace: {server.config.workspace_path}). Press Ctrl+C to stop."
        )
        threading.Event().wait()
    except KeyboardInterrupt:
        console.print("\nStopping IDE server...")
    finally:
        loop.run_until_complete(server.stop())
        loop.close()


def _ensure_utf8_output() -> None:
    """
    Use UTF-8 for stdout/stderr when the console encoding can't print Unicode.

    Windows consoles and pipes often default to cp1252, which crashes on the
    banner and status symbols; unencodable characters are replaced instead.
    """
    for stream in (sys.stdout, sys.stderr):
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if encoding != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def subcommand_names() -> set:
    """Names `joshu <name>` treats as a command; any other first word starts a task."""
    names = {"--help", "-h", "--version", "-v"}
    for command in app.registered_commands:
        name = command.name or getattr(command.callback, "__name__", "")
        names.add(name.replace("_", "-"))
    names.update(group.name for group in app.registered_groups if group.name)
    return names


TOP_LEVEL_OPTIONS = {"--help", "-h", "--version", "-v", "--install-completion", "--show-completion"}
PRINT_OPTIONS = {"-p", "--print"}


def subcommand_for_options(args: list) -> str:
    """
    The subcommand `joshu <options...>` means, as in `claude -c` / `claude -p`:
    `interactive` when every option is one it takes and there is no prompt
    (`joshu -c`, `joshu --resume id`), otherwise `run` (`joshu -p "..."`,
    `joshu -c "now add tests"`).
    """
    import inspect

    if any(a in PRINT_OPTIONS for a in args):
        return "run"
    # The options `interactive` takes, from its signature: name -> takes a value
    takes_value = {}
    for param in inspect.signature(interactive).parameters.values():
        info = param.default
        is_flag = param.annotation in (bool, "bool")
        for name in getattr(info, "param_decls", None) or ():
            takes_value[name] = not is_flag
    i = 0
    while i < len(args):
        arg = args[i]
        name = arg.split("=", 1)[0]
        if not arg.startswith("-"):
            return "run"  # a prompt
        if name not in takes_value:
            return "run"  # an option only `run` has
        i += 2 if takes_value[name] and "=" not in arg else 1
    return "interactive"


def main() -> None:
    """Main entry point."""
    _ensure_utf8_output()
    # Plain `joshu` starts a conversation (`joshu --help` lists the commands)
    if len(sys.argv) == 1:
        sys.argv.append("interactive")
    # Options without a subcommand: `joshu -c`, `joshu -p "..."`
    elif sys.argv[1].startswith("-") and sys.argv[1] not in TOP_LEVEL_OPTIONS:
        sys.argv.insert(1, subcommand_for_options(sys.argv[1:]))
    if len(sys.argv) > 1:
        first_arg = sys.argv[1]
        if first_arg not in SUBCOMMANDS and not first_arg.startswith("-"):
            prompt = " ".join(sys.argv[1:])

            global context_provider, _current_model

            config_manager, context_provider, _current_model = _get_handler("initialize_context")(
                with_context=False
            )
            print_banner(_current_model)

            sys.exit(
                execute_agent_prompt(
                    prompt,
                    model=None,
                    permission_mode=None,
                    headless=False,
                    output_format="text",
                    sandbox=config_manager.get("sandbox_enabled", True),
                )
            )

    app()


# Every command is registered by now (main() may run with `app` swapped out in tests)
SUBCOMMANDS = subcommand_names()


if __name__ == "__main__":
    main()
