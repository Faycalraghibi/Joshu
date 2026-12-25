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
app.add_typer(mcp_app, name="mcp")

from .cli_ide import ide_app  # noqa: E402
from .cli_jobs import jobs_app  # noqa: E402
from .cli_models import models_app, providers_app, use  # noqa: E402
from .cli_plugins import plugin_app  # noqa: E402
from .cli_skills import skills_app  # noqa: E402

app.add_typer(ide_app, name="ide")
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
    """Run requests and print events as JSON lines (delegates to ``joshu.ui.cli_run``)."""
    from .cli_run import run_stream_json as _run_stream_json

    return _run_stream_json(
        prompt,
        model=model,
        provider=provider,
        permission_mode=permission_mode,
        input_format=input_format,
        resume=resume,
        continue_last=continue_last,
        images=images,
        agent_options=agent_options,
        session_id=session_id,
        fork_session=fork_session,
    )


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
    """Run a prompt through the tool-using agent (delegates to ``joshu.ui.cli_run``)."""
    from .cli_run import execute_agent_prompt as _execute_agent_prompt

    return _execute_agent_prompt(
        prompt,
        model=model,
        permission_mode=permission_mode,
        headless=headless,
        output_format=output_format,
        sandbox=sandbox,
        provider=provider,
        resume=resume,
        continue_last=continue_last,
        images=images,
        agent_options=agent_options,
        session_id=session_id,
        fork_session=fork_session,
        output_schema=output_schema,
        console=console,
        restore_session_fn=_restore_session,
    )


def _restore_session(agent: Any, resume: Optional[str], continue_last: bool) -> bool:
    """Load a saved conversation into the agent (delegates to ``joshu.ui.cli_run``)."""
    from .cli_run import _restore_session as _restore_session_impl

    return _restore_session_impl(agent, resume, continue_last)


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
    from .presenters import render_status

    render_status(console)


@app.command()
def doctor(
    offline: bool = typer.Option(False, "--offline", help="Skip live model connectivity check."),
) -> None:
    """Check Python, provider, API key, model, tools, and configuration."""
    from .presenters import render_doctor

    render_doctor(console, offline=offline)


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
    from .cli_run import run_command

    run_command(
        prompt=prompt,
        interactive=interactive,
        yes=yes,
        model=model,
        sandbox=sandbox,
        verbose=verbose,
        permission_mode=permission_mode,
        print_mode=print_mode,
        output_format=output_format,
        input_format=input_format,
        provider=provider,
        resume=resume,
        continue_last=continue_last,
        image=image,
        max_budget_usd=max_budget_usd,
        max_request_tokens=max_request_tokens,
        effort=effort,
        output_schema=output_schema,
        background=background,
        system_prompt=system_prompt,
        append_system_prompt=append_system_prompt,
        allowed_tools=allowed_tools,
        disallowed_tools=disallowed_tools,
        add_dir=add_dir,
        max_turns=max_turns,
        mcp_config=mcp_config,
        settings=settings,
        session_id=session_id,
        fork_session=fork_session,
        console=console,
        current_model=_current_model,
        print_banner_fn=print_banner,
        start_interactive_fn=_start_interactive,
        get_handler_fn=_get_handler,
        run_stream_json_fn=run_stream_json,
        execute_agent_prompt_fn=execute_agent_prompt,
    )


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
