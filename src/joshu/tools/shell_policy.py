"""
Shell command policy, configuration, sandboxing, and platform command-line builders.

Owns `ShellToolConfig` (aliased as `ShellConfig`), allowlist/blocklist checks,
OS-level sandbox wrapping, Windows Git Bash detection, and multiline guards.
"""

from __future__ import annotations

import copy
import functools
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional, Tuple, Union

from joshu.tools.workspace import context_root

# Default configuration
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600  # seconds the model may give a command; longer ones run in the background
DEFAULT_MAX_OUTPUT = 10000  # Characters

# cmd.exe ends a command at the first line break: the rest never runs, and the
# command still reports success, so a multi-line `python -c` "runs" silently
MULTILINE_ON_WINDOWS = (
    "Not run: on Windows commands go through cmd.exe, which ignores everything after "
    "the first line break, so multi-line commands (python -c with several lines, "
    "heredocs) don't work. Write the script to a file with write_file and run it "
    "(e.g. `python check.py`), or put the commands on one line joined with &&."
)


@dataclass
class ShellToolConfig:
    """Configuration for shell command execution."""

    # Command restrictions
    allowlist: List[str] = field(default_factory=list)
    blocklist: List[str] = field(
        default_factory=lambda: [
            "rm -rf /",
            "rm -rf /*",
            "sudo rm",
            "format",
            "deltree",
            "mkfs",
            ":(){:|:&};:",  # Fork bomb
            "dd if=/dev/zero",
            "shutdown",
            "reboot",
            "halt",
        ]
    )

    # Execution settings
    timeout: int = DEFAULT_TIMEOUT
    max_output: int = DEFAULT_MAX_OUTPUT
    enable_interactive: bool = False
    working_directory: Optional[str] = None

    # Output settings
    strip_colors: bool = False
    use_pager: bool = False

    # OS-level sandbox (joshu.core.sandbox.Sandbox) commands are wrapped in
    sandbox: Optional[Any] = None
    # Why the agent's shell commands are refused (a required sandbox is missing)
    refusal: Optional[str] = None


# Backward-compatible alias
ShellConfig = ShellToolConfig

# Global configuration (can be overridden)
_config: ShellToolConfig = ShellToolConfig()


def set_shell_config(config: ShellToolConfig) -> None:
    """Set global shell configuration."""
    global _config
    _config = config


def get_shell_config() -> ShellToolConfig:
    """Get current shell configuration."""
    return _config


def set_shell_sandbox(sandbox: Optional[Any]) -> None:
    """Run every shell command through `sandbox` (None: run directly)."""
    get_shell_config().sandbox = sandbox


def set_shell_refusal(reason: Optional[str]) -> None:
    """Refuse the agent's shell commands with `reason` (None: run them)."""
    get_shell_config().refusal = reason


def is_command_allowed(command: str) -> Tuple[bool, str]:
    """
    Check if a command is allowed based on config.

    Args:
        command: Command string to check

    Returns:
        Tuple of (is_allowed, reason)
    """
    config = get_shell_config()

    for blocked in config.blocklist:
        if _matches_blocked(command, blocked):
            return False, f"Command contains blocked pattern: {blocked}"

    if not config.allowlist:
        return True, "Allowed by default"

    cmd_base = command.split()[0] if command.split() else ""
    for allowed in config.allowlist:
        if cmd_base == allowed or command.startswith(allowed):
            return True, f"Matched allowlist: {allowed}"

    return False, "Command not in allowlist"


def _command_names(command: str) -> List[str]:
    """Program name of each segment of a command line (split on ; & | and newlines)."""
    names = []
    for segment in re.split(r"[;&|\n]+", command):
        tokens = segment.strip().lstrip("(").split()
        while tokens and tokens[0].lower() in ("sudo", "exec", "nohup", "time"):
            tokens = tokens[1:]
        if tokens:
            name = re.split(r"[\\/]", tokens[0])[-1].lower()
            names.append(name[:-4] if name.endswith(".exe") else name)
    return names


def _matches_blocked(command: str, blocked: str) -> bool:
    """
    Match a blocklist entry against a command line.

    Single words ("format", "shutdown") match only as the program being run, so
    `ruff format` and `git log --format=...` are allowed. Phrases ("rm -rf /")
    match at word boundaries, so `rm -rf /tmp/build` is not caught by "rm -rf /".
    """
    blocked = blocked.strip().lower()
    if not blocked:
        return False

    if " " not in blocked and re.fullmatch(r"[\w.-]+", blocked):
        return any(
            name == blocked or name.startswith(blocked + ".") for name in _command_names(command)
        )

    pattern = r"(?:^|(?<=[\s;&|(]))" + re.escape(blocked)
    if blocked[-1].isalnum() or blocked[-1] == "/":
        pattern += r"(?=$|[\s;&|)])"
    return re.search(pattern, command.lower()) is not None


def _current_sandbox() -> Any:
    """Return the active sandbox adjusted for any context-local worktree root."""
    sandbox = get_shell_config().sandbox
    if sandbox is not None:
        # An editing sub-agent's worktree: the sandbox must allow writing there
        # (else it would run the command in the main working directory)
        root = context_root()
        if root is not None and root != sandbox.workspace:
            sandbox = copy.copy(sandbox)
            sandbox.workspace = root
    return sandbox


def _sandboxed_argv(command: str, cwd: Optional[str]) -> List[str]:
    """The sandbox's argument list for `command` (a sandbox must be set)."""
    return _current_sandbox().argv(command, Path(cwd) if cwd else None)


def _sandboxed(command: str, cwd: Optional[str]) -> str:
    """The command line to execute: wrapped in the sandbox when one is set."""
    sandbox = _current_sandbox()
    if sandbox is None:
        return command
    return sandbox.wrap(command, Path(cwd) if cwd else None)


@functools.lru_cache(maxsize=1)
def git_bash() -> Optional[str]:
    """
    Git for Windows' bash.exe, or None (and None off Windows). Not WSL's
    System32\\bash.exe, which sees the Windows drives under other paths.
    JOSHU_GIT_BASH_PATH names it when it's somewhere else.
    """
    if os.name != "nt":
        return None
    configured = os.environ.get("JOSHU_GIT_BASH_PATH")
    candidates = [Path(configured)] if configured else []
    git = shutil.which("git")
    if git:
        # .../Git/cmd/git.exe or .../Git/mingw64/bin/git.exe
        for parent in Path(git).resolve().parents[:3]:
            candidates.append(parent / "bin" / "bash.exe")
    for variable, folder in (
        ("ProgramFiles", "Git"),
        ("ProgramW6432", "Git"),
        ("ProgramFiles(x86)", "Git"),
        ("LOCALAPPDATA", "Programs/Git"),
    ):
        base = os.environ.get(variable)
        if base:
            candidates.append(Path(base) / folder / "bin" / "bash.exe")
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return None


def multiline_error(command: str) -> Optional[str]:
    """Why a command can't run as given on this platform, or None."""
    if os.name == "nt" and "\n" in command.strip() and git_bash() is None:
        return MULTILINE_ON_WINDOWS
    return None


def _command_line(command: str, cwd: Optional[str]) -> Tuple[Union[str, List[str]], bool]:
    """
    What to start for `command`, and whether through the shell. On Windows a
    multi-line command (python -c with several lines, a heredoc) goes to Git
    Bash: cmd.exe would run only its first line.
    """
    multiline = "\n" in command.strip()
    if multiline and get_shell_config().sandbox is not None:
        # The sandbox's own argument list, without a shell: as one command
        # line, cmd.exe would run only the first line of the command
        return _sandboxed_argv(command, cwd), False
    bash = git_bash() if multiline else None
    if bash is not None and get_shell_config().sandbox is None:
        return [bash, "-c", command], False
    return _sandboxed(command, cwd), True


build_command_line = _command_line

__all__ = [
    "DEFAULT_MAX_OUTPUT",
    "DEFAULT_TIMEOUT",
    "MAX_TIMEOUT",
    "MULTILINE_ON_WINDOWS",
    "ShellConfig",
    "ShellToolConfig",
    "_command_line",
    "_command_names",
    "_config",
    "_current_sandbox",
    "_matches_blocked",
    "_sandboxed",
    "_sandboxed_argv",
    "build_command_line",
    "get_shell_config",
    "git_bash",
    "is_command_allowed",
    "multiline_error",
    "set_shell_config",
    "set_shell_refusal",
    "set_shell_sandbox",
]
