"""Factory helpers for wiring an Agent to ConsoleAgentUI and IDE integration."""

from __future__ import annotations

import atexit
import logging
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from rich.console import Console

from joshu.core.agent import Agent
from joshu.core.config import get_config_manager
from joshu.core.permissions import (
    PermissionManager,
    PermissionMode,
    project_approvals_file,
)

if TYPE_CHECKING:
    from joshu.ui.agent_ui import ConsoleAgentUI

__all__ = [
    "create_console_agent",
    "_start_ide_integration",
]


def _resolve_agent_ui_attr(name: str, default: Any) -> Any:
    """Honor monkeypatches applied on joshu.ui.agent_ui for shared symbols."""
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        candidate = getattr(agent_ui, name, None)
        if candidate is not None and candidate is not default:
            return candidate
    return default


def create_console_agent(
    model: Optional[str] = None,
    mode: Optional[PermissionMode] = None,
    provider: Optional[str] = None,
    sandbox: bool = False,
    interactive: bool = True,
    console: Optional[Console] = None,
    quiet: bool = False,
    agent_options: Optional[Dict[str, Any]] = None,
    wait_for_mcp: bool = True,
    queued_messages_fn: Optional[Callable[[], List[str]]] = None,
    input_hint_fn: Optional[Callable[[], str]] = None,
) -> tuple[Agent, ConsoleAgentUI]:
    """
    Build an agent wired to the terminal.

    Args:
        mode: Permission mode (defaults to the configured one)
        interactive: Ask the user for approvals; False denies anything that
            needs approval (for headless runs)
        agent_options: More Agent arguments (system_prompt, append_system_prompt,
            max_turns, session_id)

    Raises:
        LLMError: if no model endpoint is configured
    """
    from joshu.core import agent as agent_module
    from joshu.core.sandbox import configure_shell_sandbox
    from joshu.hooks import configure_hooks_from_settings
    from joshu.mcp.startup import load_mcp_tools
    from joshu.ui import agent_ui as agent_ui_module

    config_getter = _resolve_agent_ui_attr("get_config_manager", get_config_manager)
    config = config_getter()
    ui = agent_ui_module.ConsoleAgentUI(
        console,
        quiet=quiet,
        queued_messages_fn=queued_messages_fn,
        input_hint_fn=input_hint_fn,
    )
    ui.can_ask_user = interactive and not quiet

    # Validate provider/model/API key before starting MCP servers so bad config
    # fails immediately instead of waiting on MCP server startup.
    extra_options = dict(agent_options or {})
    if "client" not in extra_options:
        extra_options["client"] = agent_module.create_chat_client(
            model=model,
            provider=provider,
        )

    # MCP tools are registered before the agent lists its tools (in interactive
    # mode, wait_for_mcp=False lets background MCP startup finish asynchronously
    # and attach tools to the registry without blocking or printing over the prompt;
    # registration is logged at DEBUG so stdout stays clean in `joshu run`).
    if wait_for_mcp:
        load_mcp_tools(report=None)
    else:
        load_mcp_tools(report=None, wait=False)
    untrusted = getattr(config, "untrusted_project_config", None)
    if untrusted is not None and not quiet:
        ui.console.print(
            f"[yellow]Ignoring {untrusted}: run `joshu trust` to apply this project's settings."
            "[/yellow]"
        )
    for problem in configure_hooks_from_settings(config.get("hooks") or {}):
        ui.console.print(f"[yellow]Hook configuration: {problem}[/yellow]")

    shell_sandbox, sandbox_auto_allow, sandbox_warning = configure_shell_sandbox(
        config.get("shell_sandbox"), Path.cwd()
    )
    if sandbox_warning:
        ui.console.print(f"[yellow]{sandbox_warning}[/yellow]")
    elif shell_sandbox is not None and not quiet:
        ui.console.print(f"[dim]{shell_sandbox.describe()}[/dim]")

    if mode is None:
        mode = PermissionMode.from_string(config.get("permission_mode", "default"))

    approver: Any = ui.approve if interactive else None
    start_ide = _resolve_agent_ui_attr("_start_ide_integration", _start_ide_integration)
    ide_server = start_ide(config, quiet) if interactive else None
    if ide_server is not None:
        from joshu.ide.review import ide_review_approver

        def tell(message: str) -> None:
            ui._stop_spinner()
            ui.console.print(f"[dim]{message}[/dim]")

        approver = ide_review_approver(ui.approve, ide_server, notify=tell)

    perm_cls = _resolve_agent_ui_attr("PermissionManager", PermissionManager)
    permissions = perm_cls(
        mode,
        approver=approver,
        sandbox=sandbox,
        sandboxed_shell=sandbox_auto_allow,
        approvals_file=project_approvals_file() if interactive else None,
    )
    ui.can_save_approvals = interactive
    agent_cls = _resolve_agent_ui_attr("Agent", Agent)
    agent = agent_cls(
        permissions=permissions,
        events=ui,
        model=model,
        provider=provider,
        stream=not quiet,
        persist=config.get("save_sessions", True),
        **extra_options,
    )
    if ide_server is not None:
        from joshu.ide.review import ide_context_note

        agent.context_providers.append(ide_context_note(ide_server))
    return agent, ui


def _start_ide_integration(config: Any, quiet: bool) -> Any:
    """
    The in-process IDE server for the VS Code companion (ide_integration:
    auto starts it in VS Code's integrated terminal), or None.
    """
    setting = str(config.get("ide_integration", "auto")).strip().lower()
    if setting in ("false", "off", "no", "0"):
        return None
    if setting not in ("true", "on", "yes", "1") and os.environ.get("TERM_PROGRAM") != "vscode":
        return None
    try:
        from joshu.commands.ide import ide_enable
        from joshu.ide.server import get_ide_server

        ide_enable()
        atexit.register(get_ide_server().stop_sync)
        server = get_ide_server()
        return server if server.is_running else None
    except Exception as e:
        logging.getLogger(__name__).debug(f"IDE integration not started: {e}")
        return None
