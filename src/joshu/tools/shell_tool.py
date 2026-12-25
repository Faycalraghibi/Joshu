"""
Enhanced Shell Command Tool for Joshu CLI.

Provides `@register_tool` wrappers (`run_shell_command`, `bash_output`,
`bash_input`, `kill_bash`) backed by `joshu.tools.shell_policy` and
`joshu.tools.shell_process`, with full backward-compatible re-exports.
"""

from __future__ import annotations

import logging
import os  # noqa: F401 - exposed for tests patching shell_tool.os
import re
import subprocess  # noqa: F401 - exposed for tests patching shell_tool.subprocess
import sys
import time  # noqa: F401 - exposed for tests patching shell_tool.time
import types
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from joshu.core.tool_registry import register_tool
from joshu.tools import shell_policy as _shell_policy
from joshu.tools import shell_process as _shell_process

if TYPE_CHECKING:
    from joshu.tools.shell_policy import DEFAULT_MAX_OUTPUT as DEFAULT_MAX_OUTPUT
    from joshu.tools.shell_policy import DEFAULT_TIMEOUT as DEFAULT_TIMEOUT
    from joshu.tools.shell_policy import MAX_TIMEOUT as MAX_TIMEOUT
    from joshu.tools.shell_policy import MULTILINE_ON_WINDOWS as MULTILINE_ON_WINDOWS
    from joshu.tools.shell_policy import ShellConfig as ShellConfig
    from joshu.tools.shell_policy import ShellToolConfig as ShellToolConfig
    from joshu.tools.shell_policy import _command_line as _command_line
    from joshu.tools.shell_policy import _command_names as _command_names
    from joshu.tools.shell_policy import _config as _config
    from joshu.tools.shell_policy import _current_sandbox as _current_sandbox
    from joshu.tools.shell_policy import _matches_blocked as _matches_blocked
    from joshu.tools.shell_policy import _sandboxed as _sandboxed
    from joshu.tools.shell_policy import _sandboxed_argv as _sandboxed_argv
    from joshu.tools.shell_policy import build_command_line as build_command_line
    from joshu.tools.shell_policy import get_shell_config as get_shell_config
    from joshu.tools.shell_policy import git_bash as git_bash
    from joshu.tools.shell_policy import is_command_allowed as is_command_allowed
    from joshu.tools.shell_policy import multiline_error as multiline_error
    from joshu.tools.shell_policy import set_shell_config as set_shell_config
    from joshu.tools.shell_policy import set_shell_refusal as set_shell_refusal
    from joshu.tools.shell_policy import set_shell_sandbox as set_shell_sandbox
    from joshu.tools.shell_process import _ANSI_ESCAPE as _ANSI_ESCAPE
    from joshu.tools.shell_process import INPUT_SETTLE as INPUT_SETTLE
    from joshu.tools.shell_process import KEYS as KEYS
    from joshu.tools.shell_process import LIVE_LINE_CHARS as LIVE_LINE_CHARS
    from joshu.tools.shell_process import LIVE_TAIL_LINES as LIVE_TAIL_LINES
    from joshu.tools.shell_process import MAX_INPUT_WAIT as MAX_INPUT_WAIT
    from joshu.tools.shell_process import MAX_WAIT_SECONDS as MAX_WAIT_SECONDS
    from joshu.tools.shell_process import NEW_GROUP as NEW_GROUP
    from joshu.tools.shell_process import ProcessInfo as ProcessInfo
    from joshu.tools.shell_process import _background_processes as _background_processes
    from joshu.tools.shell_process import (
        _background_processes_lock as _background_processes_lock,
    )
    from joshu.tools.shell_process import _close_sink_locked as _close_sink_locked
    from joshu.tools.shell_process import _default_cwd as _default_cwd
    from joshu.tools.shell_process import _detach as _detach
    from joshu.tools.shell_process import _detach_requested as _detach_requested
    from joshu.tools.shell_process import _detach_wake as _detach_wake
    from joshu.tools.shell_process import _detachable as _detachable
    from joshu.tools.shell_process import _foreground_running as _foreground_running
    from joshu.tools.shell_process import _kill_process_tree as _kill_process_tree
    from joshu.tools.shell_process import _live_lock as _live_lock
    from joshu.tools.shell_process import _live_tail as _live_tail
    from joshu.tools.shell_process import _remove_log as _remove_log
    from joshu.tools.shell_process import _show_live as _show_live
    from joshu.tools.shell_process import _start_in_terminal as _start_in_terminal
    from joshu.tools.shell_process import _wait_for_quiet as _wait_for_quiet
    from joshu.tools.shell_process import _write_all as _write_all
    from joshu.tools.shell_process import foreground_running as foreground_running
    from joshu.tools.shell_process import foreground_tail as foreground_tail
    from joshu.tools.shell_process import format_command_output as format_command_output
    from joshu.tools.shell_process import get_process_status as get_process_status
    from joshu.tools.shell_process import is_detachable as is_detachable
    from joshu.tools.shell_process import (
        list_background_processes as list_background_processes,
    )
    from joshu.tools.shell_process import peek_process_output as peek_process_output
    from joshu.tools.shell_process import read_process_output as read_process_output
    from joshu.tools.shell_process import request_detach as request_detach
    from joshu.tools.shell_process import run_detachable as run_detachable
    from joshu.tools.shell_process import run_shell_command as run_shell_command
    from joshu.tools.shell_process import (
        running_background_count as running_background_count,
    )
    from joshu.tools.shell_process import set_detachable as set_detachable
    from joshu.tools.shell_process import (
        start_background_process as start_background_process,
    )
    from joshu.tools.shell_process import (
        stop_background_process as stop_background_process,
    )
    from joshu.tools.shell_process import strip_ansi_codes as strip_ansi_codes
    from joshu.tools.shell_process import wait_for_output as wait_for_output

logger = logging.getLogger(__name__)


@register_tool(
    name="run_shell_command",
    description="Run a shell command; returns stdout, stderr and exit code. Use background=true for long-running commands (servers, watchers), then bash_output to read their output. The user may be asked to approve.",
    parameters={
        "type": "object",
        "properties": {
            "command": {
                "type": "string",
                "description": "Shell command to execute",
            },
            "timeout": {
                "type": "integer",
                "description": "Timeout in seconds (default: 60)",
            },
            "working_directory": {
                "type": "string",
                "description": "Directory to run command in",
            },
            "background": {
                "type": "boolean",
                "description": "Run as background process (default: false)",
            },
            "interactive": {
                "type": "boolean",
                "description": "For commands that ask questions or wait for input (REPLs, "
                "prompts, installers): runs in the background with input attached; type "
                "into it with bash_input, read it with bash_output (default: false)",
            },
        },
        "required": ["command"],
    },
    enabled=True,
    requires_approval=True,  # Shell commands require approval
)
def run_shell_command_tool(
    command: str,
    timeout: int = _shell_policy.DEFAULT_TIMEOUT,
    working_directory: Optional[str] = None,
    background: bool = False,
    interactive: bool = False,
) -> Dict[str, Any]:
    """
    Execute a shell command.

    Args:
        command: Command to execute
        timeout: Timeout in seconds
        working_directory: Working directory
        background: Run in background

    Returns:
        Dictionary with execution results
    """
    if not command or not command.strip():
        return {
            "success": False,
            "error": "Empty command provided",
        }
    refusal = _shell_policy.get_shell_config().refusal
    if refusal:
        return {"success": False, "error": refusal}
    multiline = _shell_policy.multiline_error(command)
    if multiline:
        return {"success": False, "error": multiline}

    # The model picks the timeout: within reason (use background for longer)
    timeout = max(
        1,
        min(int(timeout or _shell_policy.DEFAULT_TIMEOUT), _shell_policy.MAX_TIMEOUT),
    )
    if background or interactive:
        return _shell_process.start_background_process(
            command, cwd=working_directory, interactive=interactive
        )
    if _shell_process.is_detachable():
        return _shell_process.run_detachable(command, timeout=timeout, cwd=working_directory)
    return _shell_process.run_shell_command(command, timeout=timeout, cwd=working_directory)


@register_tool(
    name="bash_output",
    description=(
        "Read new output, status and exit code of a background command. To wait instead of "
        "polling: `until` (a regex) waits for output matching it, e.g. a server's "
        "'Listening on'; `timeout` alone waits for the command to finish (seconds, max 600)."
    ),
    parameters={
        "type": "object",
        "properties": {
            "process_id": {
                "type": "string",
                "description": "The process_id returned when the command was started",
            },
            "until": {
                "type": "string",
                "description": "Wait until new output matches this regex (or the command ends)",
            },
            "timeout": {
                "type": "integer",
                "description": "Seconds to wait at most (default 60 with until, else 0)",
            },
        },
        "required": ["process_id"],
    },
    enabled=True,
    requires_approval=False,
)
def bash_output_tool(
    process_id: str, until: Optional[str] = None, timeout: Optional[int] = None
) -> Dict[str, Any]:
    if timeout is None:
        timeout = 60 if until else 0
    with _shell_process._background_processes_lock:
        info = _shell_process._background_processes.get(process_id)
    if (until or timeout) and info is not None:
        try:
            pattern = re.compile(until) if until else None
        except re.error as e:
            return {"success": False, "error": f"Invalid regex for until: {e}"}
        waited, matched = _shell_process.wait_for_output(
            info, pattern, min(max(0, int(timeout)), _shell_process.MAX_WAIT_SECONDS)
        )
        result = _shell_process.get_process_status(process_id)
        result["waited_seconds"] = round(waited, 1)
        if pattern is not None:
            result["matched"] = matched
        return result
    return _shell_process.get_process_status(process_id)


@register_tool(
    name="bash_input",
    description=(
        "Type into a command started with run_shell_command(interactive=true): `text`, then "
        "Enter (unless enter=false), or a control `key`. Returns the output that follows, "
        "waiting up to `wait` seconds (default 2) for it to settle."
    ),
    parameters={
        "type": "object",
        "properties": {
            "process_id": {"type": "string"},
            "text": {"type": "string", "description": "What to type"},
            "enter": {
                "type": "boolean",
                "description": "Press Enter after the text (default true)",
            },
            "key": {"type": "string", "enum": sorted(_shell_process.KEYS)},
            "wait": {"type": "integer", "description": "Seconds to wait for output (default 2)"},
        },
        "required": ["process_id"],
    },
    enabled=True,
    requires_approval=True,  # what's typed can run commands, like run_shell_command
)
def bash_input_tool(
    process_id: str,
    text: str = "",
    enter: bool = True,
    key: Optional[str] = None,
    wait: int = 2,
) -> Dict[str, Any]:
    with _shell_process._background_processes_lock:
        info = _shell_process._background_processes.get(process_id)
    if info is None:
        return {"success": False, "error": f"Process not found: {process_id}"}
    if info.send_input is None:
        return {
            "success": False,
            "error": "This command has no input: start it with run_shell_command(interactive=true)",
        }
    if info.process.poll() is not None:
        result = _shell_process.get_process_status(process_id)
        result["success"] = False
        result["error"] = "The command has ended"
        return result
    if text:
        allowed, reason = _shell_policy.is_command_allowed(text)
        if not allowed:
            return {"success": False, "error": f"Input not allowed: {reason}"}
    keys = _shell_process.KEYS
    if key is not None and key not in keys:
        return {"success": False, "error": f"key must be one of: {', '.join(sorted(keys))}"}

    if key is not None and not info.terminal:
        if key == "ctrl_d" and info.close_input is not None:
            info.close_input()  # end of input, for a pipe
            info.send_input = None
        else:
            return {
                "success": False,
                "error": f"{key} needs a terminal (Windows commands get a pipe); "
                "use kill_bash to stop the command",
            }
    else:
        data = text.encode("utf-8")
        if key is None and enter:
            data += b"\r" if info.terminal else b"\n"
        elif key is not None:
            data += keys[key]
        try:
            if data:
                info.send_input(data)
        except (OSError, ValueError) as e:
            return {"success": False, "error": f"Could not write to the command: {e}"}
    _shell_process._wait_for_quiet(info, min(max(0, int(wait)), _shell_process.MAX_INPUT_WAIT))
    return _shell_process.get_process_status(process_id)


@register_tool(
    name="kill_bash",
    description="Stop a command started with run_shell_command(background=true).",
    parameters={
        "type": "object",
        "properties": {
            "process_id": {
                "type": "string",
                "description": "The process_id returned when the command was started",
            }
        },
        "required": ["process_id"],
    },
    enabled=True,
    requires_approval=False,
)
def kill_bash_tool(process_id: str) -> Dict[str, Any]:
    return _shell_process.stop_background_process(process_id)


# =============================================================================
# BACKWARD-COMPATIBLE RE-EXPORT PROXY
# =============================================================================

_FORWARD: Dict[str, types.ModuleType] = {
    **{name: _shell_policy for name in _shell_policy.__all__},
    **{name: _shell_process for name in _shell_process.__all__},
}


class _ShellToolModule(types.ModuleType):
    """Forward policy and process attribute access/mutations to their canonical modules."""

    def __getattr__(self, name: str) -> Any:
        target = _FORWARD.get(name)
        if target is not None:
            return getattr(target, name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        target = _FORWARD.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        target = _FORWARD.get(name)
        if target is not None:
            delattr(target, name)
            return
        super().__delattr__(name)

    def __dir__(self) -> List[str]:
        return sorted(set(super().__dir__()) | set(_FORWARD))


sys.modules[__name__].__class__ = _ShellToolModule
