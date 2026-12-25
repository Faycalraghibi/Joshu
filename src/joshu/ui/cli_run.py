"""Agent execution and `joshu run` command helpers extracted from `joshu.ui.cli`."""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, Sequence

import typer
from rich.console import Console


def _error_console(
    output_format: str = "text",
    input_format: str = "text",
    output_schema: Any = None,
    fallback: Optional[Console] = None,
) -> Console:
    """Return a stderr console in structured/JSON modes so stdout stays strictly pure."""
    if (
        output_format in ("json", "stream-json")
        or input_format == "stream-json"
        or output_schema is not None
    ):
        return Console(stderr=True)
    return fallback if fallback is not None else Console(stderr=True)


def _restore_session(agent: Any, resume: Optional[str], continue_last: bool) -> bool:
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
    *,
    console: Optional[Console] = None,
    restore_session_fn: Optional[Callable[[Any, Optional[str], bool], bool]] = None,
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

    from joshu.core.images import ImageError
    from joshu.core.llm_client import LLMError
    from joshu.core.permissions import PermissionMode
    from joshu.ui.presenters import prepare_prompt_inputs

    from .agent_ui import create_console_agent

    out_console = console if console is not None else Console()
    restore_fn = restore_session_fn if restore_session_fn is not None else _restore_session

    try:
        mode = PermissionMode.from_string(permission_mode) if permission_mode else None
    except ValueError as e:
        _error_console(
            output_format=output_format,
            output_schema=output_schema,
            fallback=out_console,
        ).print(f"[red]{e}[/red]")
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
        if not restore_fn(agent, resume, continue_last):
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

        try:
            prepared = prepare_prompt_inputs(prompt, images=images, validate_images=True)
        except ImageError as e:
            Console(stderr=True).print(f"[red]{e}[/red]")
            return 2
        prompt = prepared.prompt
        attached = prepared.images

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


def run_command(
    *,
    prompt: Optional[str],
    interactive: bool,
    yes: bool,
    model: Optional[str],
    sandbox: Optional[bool],
    verbose: bool,
    permission_mode: Optional[str],
    print_mode: bool,
    output_format: str,
    input_format: str,
    provider: Optional[str],
    resume: Optional[str],
    continue_last: bool,
    image: Optional[List[str]],
    max_budget_usd: Optional[float],
    max_request_tokens: Optional[int],
    effort: Optional[str],
    output_schema: Optional[str],
    background: bool,
    system_prompt: Optional[str],
    append_system_prompt: Optional[str],
    allowed_tools: Optional[List[str]],
    disallowed_tools: Optional[List[str]],
    add_dir: Optional[List[str]],
    max_turns: Optional[int],
    mcp_config: Optional[List[str]],
    settings: Optional[str],
    session_id: Optional[str],
    fork_session: bool,
    console: Console,
    current_model: Optional[str],
    print_banner_fn: Callable[[Optional[str]], Any],
    start_interactive_fn: Callable[..., Any],
    get_handler_fn: Callable[[str], Any],
    run_stream_json_fn: Callable[..., int],
    execute_agent_prompt_fn: Callable[..., int],
) -> None:
    """Execute the `joshu run` CLI command with injectable callbacks for testability."""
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

    err_console = _error_console(
        output_format=output_format,
        input_format=input_format,
        output_schema=output_schema,
        fallback=console,
    )

    if effort is not None:
        from joshu.core.config import get_config_manager

        if not get_config_manager().set("effort", effort):
            err_console.print(
                f"[red]Unknown effort '{effort}'. Use low, medium, high, xhigh or max.[/red]"
            )
            raise typer.Exit(code=2)

    streaming = "stream-json" in (output_format, input_format)
    headless = print_mode or output_format in ("json", "stream-json") or streaming
    schema: Optional[Dict[str, Any]] = None
    if output_schema is not None:
        from joshu.core.structured_output import SchemaError, load_schema

        if streaming or interactive:
            Console(stderr=True).print(
                "[red]--output-schema works with text or json output only.[/red]"
            )
            raise typer.Exit(code=2)
        try:
            schema = load_schema(output_schema)
        except SchemaError as e:
            Console(stderr=True).print(f"[red]{e}[/red]")
            raise typer.Exit(code=2)
        headless = True

    if not headless:
        print_banner_fn(current_model)

    if interactive:
        start_interactive_fn(model, sandbox, verbose, provider, resume, continue_last)
        return

    if streaming:
        get_handler_fn("setup_logging")(verbose)
        raise typer.Exit(
            code=run_stream_json_fn(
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
        err_console.print("[red]Error: Prompt is required for non-interactive mode.[/red]")
        err_console.print(
            "[dim]Use --interactive or -i for interactive mode without a prompt.[/dim]"
        )
        raise typer.Exit(code=1)

    if output_format not in ("text", "json"):
        err_console.print(f"[red]Unknown output format '{output_format}'. Use text or json.[/red]")
        raise typer.Exit(code=2)

    from joshu.core.config import get_config_manager

    config_manager = get_config_manager()
    if sandbox is None:
        sandbox = config_manager.get("sandbox_enabled", True)
    if yes and permission_mode is None:
        permission_mode = "bypass"

    get_handler_fn("setup_logging")(verbose)
    exit_code = execute_agent_prompt_fn(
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
