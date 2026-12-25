"""
Enhanced Shell Command Tool for Joshu CLI.

Provides controlled shell command execution with:
- Interactive and non-interactive modes
- Allowlist/blocklist command restrictions
- Background process support
- Output processing and formatting
"""

from __future__ import annotations

import collections
import functools
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from uuid import uuid4

from joshu.core.secrets import child_environment
from joshu.core.tool_registry import register_tool

logger = logging.getLogger(__name__)

# Default configuration
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600  # seconds the model may give a command; longer ones run in the background
DEFAULT_MAX_OUTPUT = 10000  # Characters


@dataclass
class ShellConfig:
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


# Global configuration (can be overridden)
_config: ShellConfig = ShellConfig()


def set_shell_config(config: ShellConfig) -> None:
    """Set global shell configuration."""
    global _config
    _config = config


def get_shell_config() -> ShellConfig:
    """Get current shell configuration."""
    return _config


@dataclass
class ProcessInfo:
    """Information about a running background process."""

    process_id: str
    command: str
    pid: int
    started_at: str
    process: subprocess.Popen
    # stdout and stderr go to this file, so output can be read while it runs
    log_path: Optional[Path] = None
    read_offset: int = 0
    # Started with interactive=true: bash_input writes to it
    send_input: Optional[Callable[[bytes], None]] = None
    close_input: Optional[Callable[[], None]] = None
    close_log: Optional[Callable[[], None]] = None
    terminal: bool = False  # a pseudo-terminal (Linux, macOS), else pipes


# Background process registry
_background_processes: Dict[str, ProcessInfo] = {}
_background_processes_lock = threading.Lock()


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


def set_shell_sandbox(sandbox: Optional[Any]) -> None:
    """Run every shell command through `sandbox` (None: run directly)."""
    get_shell_config().sandbox = sandbox


def set_shell_refusal(reason: Optional[str]) -> None:
    """Refuse the agent's shell commands with `reason` (None: run them)."""
    get_shell_config().refusal = reason


def _sandboxed_argv(command: str, cwd: Optional[str]) -> List[str]:
    """The sandbox's argument list for `command` (a sandbox must be set)."""
    from pathlib import Path

    return _current_sandbox().argv(command, Path(cwd) if cwd else None)


def _current_sandbox() -> Any:
    sandbox = get_shell_config().sandbox
    if sandbox is not None:
        from joshu.tools.filesystem_tools import context_root

        root = context_root()
        if root is not None and root != sandbox.workspace:
            import copy

            sandbox = copy.copy(sandbox)
            sandbox.workspace = root
    return sandbox


def _sandboxed(command: str, cwd: Optional[str]) -> str:
    """The command line to execute: wrapped in the sandbox when one is set."""
    sandbox = get_shell_config().sandbox
    if sandbox is not None:
        # An editing sub-agent's worktree: the sandbox must allow writing there
        # (else it would run the command in the main working directory)
        from joshu.tools.filesystem_tools import context_root

        root = context_root()
        if root is not None and root != sandbox.workspace:
            import copy

            sandbox = copy.copy(sandbox)
            sandbox.workspace = root
    if sandbox is None:
        return command
    from pathlib import Path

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


_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi_codes(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return _ANSI_ESCAPE.sub("", text)


def _default_cwd(cwd: Optional[str]) -> Optional[str]:
    """
    Commands run in the agent's workspace (an editing sub-agent's worktree, or
    the root the file tools use), relative paths too; not the process's
    current directory, which an SDK session's `cwd` doesn't change.
    """
    from joshu.tools import filesystem_tools

    root = filesystem_tools.context_root() or filesystem_tools._workspace_root
    if root is None:
        return cwd
    if not cwd:
        return str(root)
    path = Path(cwd)
    return str(path if path.is_absolute() else root / path)


def run_shell_command(
    command: str,
    timeout: Optional[int] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    strip_colors: bool = False,
) -> Dict[str, Any]:
    """
    Execute a shell command synchronously.

    Args:
        command: Command string to execute
        timeout: Timeout in seconds
        cwd: Working directory
        env: Environment variables
        strip_colors: Whether to strip ANSI color codes

    Returns:
        Dictionary with execution results
    """
    config = get_shell_config()
    timeout = timeout or config.timeout
    cwd = _default_cwd(cwd) or config.working_directory

    allowed, reason = is_command_allowed(command)
    if not allowed:
        return {
            "success": False,
            "error": f"Command not allowed: {reason}",
            "exit_code": -1,
        }

    try:
        process_env = child_environment()
        if env:
            process_env.update(env)

        args, use_shell = _command_line(command, cwd)
        process = subprocess.Popen(
            args,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            cwd=cwd,
            env=process_env,
            encoding="utf-8",
            errors="replace",
            **NEW_GROUP,
        )
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Stop the whole tree: killing only the shell leaves its children
            # running, and their open pipes would keep communicate() waiting
            _kill_process_tree(process)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise
        result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)

        # Strip colors if requested
        if strip_colors or config.strip_colors:
            stdout = strip_ansi_codes(stdout)
            stderr = strip_ansi_codes(stderr)

        # Truncate output if too long
        if len(stdout) > config.max_output:
            stdout = stdout[: config.max_output] + "\n... (truncated)"
        if len(stderr) > config.max_output:
            stderr = stderr[: config.max_output] + "\n... (truncated)"

        return {
            "success": result.returncode == 0,
            "exit_code": result.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "command": command,
        }

    except subprocess.TimeoutExpired:
        return {
            "success": False,
            "error": f"Command timed out after {timeout} seconds",
            "exit_code": -1,
            "command": command,
        }
    except Exception as e:
        logger.error(f"Shell command error: {e}")
        return {
            "success": False,
            "error": str(e),
            "exit_code": -1,
            "command": command,
        }


# Ctrl+B in interactive mode: move the running foreground command to the background
_detachable = False
_detach_requested = threading.Event()
_foreground_running = threading.Event()
_detach_wake = threading.Event()
# The last lines the foreground command printed, shown under the spinner
LIVE_TAIL_LINES = 4
LIVE_LINE_CHARS = 300
_live_tail: "collections.deque[str]" = collections.deque(maxlen=LIVE_TAIL_LINES)
_live_lock = threading.Lock()


def foreground_tail() -> List[str]:
    """The last few non-empty lines of the running foreground command (interactive mode)."""
    with _live_lock:
        return list(_live_tail)


def _show_live(chunk: str) -> None:
    line = strip_ansi_codes(chunk).rstrip()
    if line.strip():
        with _live_lock:
            _live_tail.append(line[:LIVE_LINE_CHARS])


def set_detachable(enabled: bool) -> None:
    """Run foreground commands so Ctrl+B can move them to the background (interactive mode)."""
    global _detachable
    _detachable = enabled


def request_detach() -> bool:
    """Ctrl+B: move the running foreground command to the background. False if none runs."""
    if not _foreground_running.is_set():
        return False
    _detach_requested.set()
    _detach_wake.set()
    return True


def foreground_running() -> bool:
    return _foreground_running.is_set()


def run_detachable(
    command: str, timeout: Optional[int] = None, cwd: Optional[str] = None
) -> Dict[str, Any]:
    """
    Like run_shell_command, but while it runs Ctrl+B (request_detach) moves the
    command to the background: what it printed so far and everything after goes
    to its log, and it is listed in /bashes and readable with bash_output.
    """
    config = get_shell_config()
    timeout = timeout or config.timeout
    cwd = _default_cwd(cwd) or config.working_directory
    allowed, reason = is_command_allowed(command)
    if not allowed:
        return {"success": False, "error": f"Command not allowed: {reason}", "exit_code": -1}

    lock = threading.Lock()
    buffers: Dict[str, List[str]] = {"stdout": [], "stderr": []}
    sink: List[Any] = []  # the log file, once moved to the background
    detached = [False]
    remaining_readers = [2]

    def drain(stream: Any, name: str) -> None:
        try:
            for chunk in iter(stream.readline, ""):
                with lock:
                    buffers[name].append(chunk)
                    if sink and not sink[0].closed:
                        try:
                            sink[0].write(chunk.encode("utf-8", "replace"))
                            sink[0].flush()
                        except ValueError:
                            pass
                    is_foreground = not detached[0]
                if is_foreground:
                    _show_live(chunk)
        finally:
            try:
                stream.close()
            except OSError:
                pass
            with lock:
                remaining_readers[0] -= 1
                if remaining_readers[0] == 0 and sink:
                    _close_sink_locked(sink)

    args, use_shell = _command_line(command, cwd)
    try:
        process = subprocess.Popen(
            args,
            shell=use_shell,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            env=child_environment(),
            **NEW_GROUP,
        )
    except Exception as e:
        return {"success": False, "error": str(e), "exit_code": -1, "command": command}
    with _live_lock:
        _live_tail.clear()
    readers = [
        threading.Thread(target=drain, args=(process.stdout, "stdout"), daemon=True),
        threading.Thread(target=drain, args=(process.stderr, "stderr"), daemon=True),
    ]
    for reader in readers:
        reader.start()

    _detach_requested.clear()
    _detach_wake.clear()
    _foreground_running.set()

    def _notify_exit() -> None:
        if hasattr(process, "wait"):
            process.wait()
        _detach_wake.set()

    threading.Thread(target=_notify_exit, daemon=True).start()
    deadline = time.monotonic() + timeout
    try:
        while True:
            _detach_wake.clear()
            if process.poll() is not None:
                break
            if _detach_requested.is_set():
                return _detach(
                    process,
                    command,
                    lock,
                    buffers,
                    sink,
                    readers=readers,
                    remaining_readers=remaining_readers,
                    detached=detached,
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                _kill_process_tree(process)
                return {
                    "success": False,
                    "error": f"Command timed out after {timeout} seconds",
                    "exit_code": -1,
                    "command": command,
                }
            _detach_wake.wait(timeout=remaining)
    finally:
        _foreground_running.clear()
        _detach_requested.clear()
        with _live_lock:
            _live_tail.clear()
    for reader in readers:
        reader.join(timeout=5)
    stdout, stderr = "".join(buffers["stdout"]), "".join(buffers["stderr"])
    if config.strip_colors:
        stdout, stderr = strip_ansi_codes(stdout), strip_ansi_codes(stderr)
    if len(stdout) > config.max_output:
        stdout = stdout[: config.max_output] + "\n... (truncated)"
    if len(stderr) > config.max_output:
        stderr = stderr[: config.max_output] + "\n... (truncated)"
    return {
        "success": process.returncode == 0,
        "exit_code": process.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "command": command,
    }


def _close_sink_locked(sink: List[Any]) -> None:
    """Close and clear the detached log file handle (caller holds the drain lock)."""
    while sink:
        handle = sink.pop()
        try:
            handle.close()
        except OSError:
            pass


def _detach(
    process: Any,
    command: str,
    lock: Any,
    buffers: Dict[str, List[str]],
    sink: List[Any],
    readers: Optional[List[threading.Thread]] = None,
    remaining_readers: Optional[List[int]] = None,
    detached: Optional[List[bool]] = None,
) -> Dict[str, Any]:
    process_id = str(uuid4())[:8]
    log_path = Path(tempfile.gettempdir()) / f"joshu-bg-{process_id}.log"
    with lock:
        if detached is not None:
            detached[0] = True
        so_far = "".join(buffers["stdout"]) + "".join(buffers["stderr"])
        encoded = so_far.encode("utf-8", "replace")
        log = open(log_path, "wb")
        log.write(encoded)
        log.flush()
        if remaining_readers is not None and remaining_readers[0] <= 0:
            log.close()
        else:
            sink.append(log)

    def close_log() -> None:
        if readers:
            for reader in readers:
                reader.join(timeout=2)
        with lock:
            _close_sink_locked(sink)

    with _background_processes_lock:
        _background_processes[process_id] = ProcessInfo(
            process_id=process_id,
            command=command,
            pid=process.pid,
            started_at=datetime.now().isoformat(),
            process=process,
            log_path=log_path,
            read_offset=len(encoded),
            close_log=close_log,
        )
    logger.info(f"Moved to the background (Ctrl+B): {process_id} {command}")
    tail = so_far[-2000:]
    return {
        "success": True,
        "backgrounded": True,
        "process_id": process_id,
        "stdout": tail,
        "command": command,
        "message": (
            f"The user moved this command to the background (Ctrl+B) as {process_id}; it "
            "keeps running. Read its new output with bash_output, stop it with kill_bash."
        ),
    }


# Commands start in their own process group (POSIX), so the whole tree can be stopped
NEW_GROUP: Dict[str, Any] = {} if os.name == "nt" else {"start_new_session": True}


def _kill_process_tree(process: Any) -> None:
    """Stop a command and every process it started."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
        return
    import signal

    try:
        pgid = os.getpgid(process.pid)
        if pgid != os.getpgrp():
            os.killpg(pgid, signal.SIGKILL)
        else:
            process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        process.kill()


def _start_in_terminal(
    args: Union[str, List[str]],
    use_shell: bool,
    cwd: Optional[str],
    env: Dict[str, str],
    log_path: Path,
) -> Tuple[subprocess.Popen, Callable[[bytes], None], Callable[[], None]]:
    """Start the command on a pseudo-terminal (POSIX); its output is copied to the log."""
    import fcntl
    import pty
    import termios

    master, slave = pty.openpty()

    def controlling_terminal() -> None:  # runs in the child: own session, the pty as its tty
        os.setsid()
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)

    try:
        process = subprocess.Popen(
            args,
            shell=use_shell,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            cwd=cwd,
            env=env,
            preexec_fn=controlling_terminal,
        )
    finally:
        os.close(slave)
    log = open(log_path, "wb")

    def pump() -> None:
        try:
            while True:
                data = os.read(master, 4096)
                if not data:
                    break
                log.write(data)
                log.flush()
        except OSError:
            pass  # EIO: the command closed the terminal
        finally:
            log.close()

    threading.Thread(target=pump, name="joshu-pty", daemon=True).start()

    def close() -> None:
        try:
            os.close(master)
        except OSError:
            pass

    return process, lambda data: _write_all(master, data), close


def _write_all(fd: int, data: bytes) -> None:
    while data:
        data = data[os.write(fd, data) :]


def start_background_process(
    command: str,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
    interactive: bool = False,
) -> Dict[str, Any]:
    """
    Start a command as a background process.

    Args:
        command: Command string to execute
        cwd: Working directory
        env: Environment variables
        interactive: Attach an input (a pseudo-terminal on POSIX, a pipe on
            Windows) that bash_input writes to

    Returns:
        Dictionary with process info
    """
    config = get_shell_config()
    cwd = _default_cwd(cwd) or config.working_directory

    # Check if command is allowed
    allowed, reason = is_command_allowed(command)
    if not allowed:
        return {
            "success": False,
            "error": f"Command not allowed: {reason}",
        }

    try:
        process_env = child_environment()
        if env:
            process_env.update(env)

        process_id = str(uuid4())[:8]
        log_path = Path(tempfile.gettempdir()) / f"joshu-bg-{process_id}.log"
        args, use_shell = _command_line(command, cwd)
        send_input: Optional[Callable[[bytes], None]] = None
        close_input: Optional[Callable[[], None]] = None
        terminal = interactive and os.name != "nt"
        if terminal:
            process, send_input, close_input = _start_in_terminal(
                args, use_shell, cwd, process_env, log_path
            )
        else:
            with open(log_path, "wb") as log:
                process = subprocess.Popen(
                    args,
                    shell=use_shell,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
                    cwd=cwd,
                    env=process_env,
                    **NEW_GROUP,
                )
            if interactive:
                pipe = process.stdin
                assert pipe is not None

                def send_input(data: bytes) -> None:
                    pipe.write(data)
                    pipe.flush()

                close_input = pipe.close

        info = ProcessInfo(
            process_id=process_id,
            command=command,
            pid=process.pid,
            started_at=datetime.now().isoformat(),
            process=process,
            log_path=log_path,
            send_input=send_input,
            close_input=close_input,
            terminal=terminal,
        )
        with _background_processes_lock:
            _background_processes[process_id] = info

        logger.info(f"Started background process {process_id}: {command}")

        message = f"Background process started with ID: {process_id}"
        if interactive:
            message += (
                ". Type into it with bash_input"
                + ("" if terminal else " (input is a pipe, not a terminal)")
                + "; read with bash_output."
            )
        return {
            "success": True,
            "process_id": process_id,
            "pid": process.pid,
            "command": command,
            "message": message,
        }

    except Exception as e:
        logger.error(f"Failed to start background process: {e}")
        return {
            "success": False,
            "error": str(e),
        }


def get_process_status(process_id: str) -> Dict[str, Any]:
    """
    Get status of a background process.

    Args:
        process_id: Process identifier

    Returns:
        Dictionary with process status
    """
    with _background_processes_lock:
        info = _background_processes.get(process_id)
    if info is None:
        return {
            "success": False,
            "error": f"Process not found: {process_id}",
        }

    poll = info.process.poll()
    result: Dict[str, Any] = {
        "success": True,
        "process_id": process_id,
        "status": "running" if poll is None else "completed",
        "pid": info.pid,
        "command": info.command,
        "started_at": info.started_at,
        "output": read_process_output(info),
    }
    if poll is not None:
        result["exit_code"] = poll
    return result


def read_process_output(info: ProcessInfo, new_only: bool = True, limit: int = 20000) -> str:
    """Output written by a background process (since the last read when new_only)."""
    if info.log_path is None or not info.log_path.is_file():
        return ""
    start = info.read_offset if new_only else 0
    with open(info.log_path, "rb") as log:
        if start:
            log.seek(start)
        chunk = log.read()
        info.read_offset = log.tell()
    text = strip_ansi_codes(chunk.decode("utf-8", errors="replace"))
    if len(text) > limit:
        text = "[... earlier output omitted]\n" + text[-limit:]
    return text


def peek_process_output(info: ProcessInfo, limit: int = 65536) -> str:
    """The end of a background process's output, without moving the agent's read offset."""
    if info.log_path is None or not info.log_path.is_file():
        return ""
    with open(info.log_path, "rb") as log:
        log.seek(0, 2)
        size = log.tell()
        log.seek(max(0, size - limit))
        data = log.read()
    return strip_ansi_codes(data.decode("utf-8", errors="replace"))


def running_background_count() -> int:
    """Background processes still running."""
    with _background_processes_lock:
        processes = list(_background_processes.values())
    return sum(1 for p in processes if p.process.poll() is None)


def list_background_processes() -> List[ProcessInfo]:
    """Background processes started in this session, oldest first."""
    with _background_processes_lock:
        return list(_background_processes.values())


def stop_background_process(process_id: str) -> Dict[str, Any]:
    """
    Stop a background process.

    Args:
        process_id: Process identifier

    Returns:
        Dictionary with stop result
    """
    with _background_processes_lock:
        info = _background_processes.get(process_id)
    if info is None:
        return {
            "success": False,
            "error": f"Process not found: {process_id}",
        }

    if info.close_input is not None:
        try:
            info.close_input()
        except OSError:
            pass
    if info.process.poll() is not None:
        with _background_processes_lock:
            _background_processes.pop(process_id, None)
        if info.close_log is not None:
            info.close_log()
        _remove_log(info)
        return {"success": True, "message": f"Process {process_id} had already finished"}

    try:
        # The whole tree: terminating only the shell left what it started running
        _kill_process_tree(info.process)
        try:
            info.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            info.process.kill()
        with _background_processes_lock:
            _background_processes.pop(process_id, None)
        if info.close_log is not None:
            info.close_log()
        _remove_log(info)
        return {"success": True, "message": f"Process {process_id} stopped"}
    except Exception as e:
        return {
            "success": False,
            "error": str(e),
        }


def _remove_log(info: "ProcessInfo") -> None:
    if info.log_path is not None:
        try:
            info.log_path.unlink(missing_ok=True)
        except OSError:
            pass  # still open on Windows: removed at exit


# cmd.exe ends a command at the first line break: the rest never runs, and the
# command still reports success, so a multi-line `python -c` "runs" silently
MULTILINE_ON_WINDOWS = (
    "Not run: on Windows commands go through cmd.exe, which ignores everything after "
    "the first line break, so multi-line commands (python -c with several lines, "
    "heredocs) don't work. Write the script to a file with write_file and run it "
    "(e.g. `python check.py`), or put the commands on one line joined with &&."
)


def multiline_error(command: str) -> Optional[str]:
    """Why a command can't run as given on this platform, or None."""
    if os.name == "nt" and "\n" in command.strip() and git_bash() is None:
        return MULTILINE_ON_WINDOWS
    return None


# Register the tool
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
    timeout: int = DEFAULT_TIMEOUT,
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
    refusal = get_shell_config().refusal
    if refusal:
        return {"success": False, "error": refusal}
    multiline = multiline_error(command)
    if multiline:
        return {"success": False, "error": multiline}

    # The model picks the timeout: within reason (use background for longer)
    timeout = max(1, min(int(timeout or DEFAULT_TIMEOUT), MAX_TIMEOUT))
    if background or interactive:
        return start_background_process(command, cwd=working_directory, interactive=interactive)
    if _detachable:
        return run_detachable(command, timeout=timeout, cwd=working_directory)
    return run_shell_command(command, timeout=timeout, cwd=working_directory)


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
    with _background_processes_lock:
        info = _background_processes.get(process_id)
    if (until or timeout) and info is not None:
        try:
            pattern = re.compile(until) if until else None
        except re.error as e:
            return {"success": False, "error": f"Invalid regex for until: {e}"}
        waited, matched = wait_for_output(
            info, pattern, min(max(0, int(timeout)), MAX_WAIT_SECONDS)
        )
        result = get_process_status(process_id)
        result["waited_seconds"] = round(waited, 1)
        if pattern is not None:
            result["matched"] = matched
        return result
    return get_process_status(process_id)


# Longest bash_output waits for a background command
MAX_WAIT_SECONDS = 600


def wait_for_output(
    info: ProcessInfo, pattern: Optional["re.Pattern[str]"], timeout: float
) -> Tuple[float, bool]:
    """
    Wait until the output not read yet matches `pattern` (or, without one, until
    the command ends), the command ends, or `timeout` passes. Nothing is
    consumed: the caller reads the output afterwards.

    Returns:
        Seconds waited, and whether the pattern matched
    """
    started = time.monotonic()
    while True:
        if pattern is not None and info.log_path is not None and info.log_path.is_file():
            with open(info.log_path, "rb") as log:
                if info.read_offset:
                    log.seek(info.read_offset)
                new = log.read()
            text = strip_ansi_codes(new.decode("utf-8", errors="replace"))
            if pattern.search(text):
                return time.monotonic() - started, True
        if info.process.poll() is not None:
            return time.monotonic() - started, False
        if time.monotonic() - started >= timeout:
            return time.monotonic() - started, False
        time.sleep(0.2)


# Control keys bash_input can send to a terminal
KEYS = {"ctrl_c": b"\x03", "ctrl_d": b"\x04", "ctrl_z": b"\x1a", "escape": b"\x1b", "tab": b"\t"}
INPUT_SETTLE = 0.4  # output quiet this long after input: the command is waiting again
MAX_INPUT_WAIT = 30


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
            "key": {"type": "string", "enum": sorted(KEYS)},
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
    with _background_processes_lock:
        info = _background_processes.get(process_id)
    if info is None:
        return {"success": False, "error": f"Process not found: {process_id}"}
    if info.send_input is None:
        return {
            "success": False,
            "error": "This command has no input: start it with run_shell_command(interactive=true)",
        }
    if info.process.poll() is not None:
        result = get_process_status(process_id)
        result["success"] = False
        result["error"] = "The command has ended"
        return result
    if text:
        allowed, reason = is_command_allowed(text)
        if not allowed:
            return {"success": False, "error": f"Input not allowed: {reason}"}
    if key is not None and key not in KEYS:
        return {"success": False, "error": f"key must be one of: {', '.join(sorted(KEYS))}"}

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
            data += KEYS[key]
        try:
            if data:
                info.send_input(data)
        except (OSError, ValueError) as e:
            return {"success": False, "error": f"Could not write to the command: {e}"}
    _wait_for_quiet(info, min(max(0, int(wait)), MAX_INPUT_WAIT))
    return get_process_status(process_id)


def _wait_for_quiet(info: ProcessInfo, timeout: float) -> None:
    """Wait until the command's output stops growing for a moment, it ends, or `timeout` passes."""
    deadline = time.monotonic() + timeout
    size, changed_at = -1, time.monotonic()
    while time.monotonic() < deadline and info.process.poll() is None:
        try:
            now_size = info.log_path.stat().st_size if info.log_path is not None else 0
        except OSError:
            now_size = 0
        if now_size != size:
            size, changed_at = now_size, time.monotonic()
        elif now_size > info.read_offset and time.monotonic() - changed_at >= INPUT_SETTLE:
            return
        time.sleep(0.05)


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
    return stop_background_process(process_id)
