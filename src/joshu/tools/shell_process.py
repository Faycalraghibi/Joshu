"""
Shell process execution, live output tailing, background process registry,
POSIX pseudo-terminal support, and process-tree cleanup.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from uuid import uuid4

from joshu.core.secrets import child_environment
from joshu.tools import shell_policy, workspace

logger = logging.getLogger(__name__)

_ANSI_ESCAPE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")

# Commands start in their own process group (POSIX), so the whole tree can be stopped
NEW_GROUP: Dict[str, Any] = {} if os.name == "nt" else {"start_new_session": True}

# The last lines the foreground command printed, shown under the spinner
LIVE_TAIL_LINES = 4
LIVE_LINE_CHARS = 300

# Longest bash_output waits for a background command
MAX_WAIT_SECONDS = 600

# Control keys bash_input can send to a terminal
KEYS = {"ctrl_c": b"\x03", "ctrl_d": b"\x04", "ctrl_z": b"\x1a", "escape": b"\x1b", "tab": b"\t"}
INPUT_SETTLE = 0.4  # output quiet this long after input: the command is waiting again
MAX_INPUT_WAIT = 30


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

# Ctrl+B in interactive mode: move the running foreground command to the background
_detachable = False
_detach_requested = threading.Event()
_foreground_running = threading.Event()
_detach_wake = threading.Event()
_live_tail: "collections.deque[str]" = collections.deque(maxlen=LIVE_TAIL_LINES)
_live_lock = threading.Lock()


def strip_ansi_codes(text: str) -> str:
    """Remove ANSI escape codes from text."""
    return _ANSI_ESCAPE.sub("", text)


def _default_cwd(cwd: Optional[str]) -> Optional[str]:
    """
    Commands run in the agent's workspace (an editing sub-agent's worktree, or
    the root the file tools use), relative paths too; not the process's
    current directory, which an SDK session's `cwd` doesn't change.
    """
    root = workspace.configured_workspace_root()
    if root is None:
        return cwd
    if not cwd:
        return str(root)
    path = Path(cwd)
    return str(path if path.is_absolute() else root / path)


def _build_process_env(env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a sanitized child environment merged with optional overrides."""
    process_env = child_environment()
    if env:
        process_env.update(env)
    return process_env


def _prepare_execution(
    command: str,
    timeout: Optional[int] = None,
    cwd: Optional[str] = None,
    env: Optional[Dict[str, str]] = None,
) -> Tuple[
    Optional[Dict[str, Any]],
    shell_policy.ShellToolConfig,
    int,
    Optional[str],
    Dict[str, str],
    Union[str, List[str]],
    bool,
]:
    """
    Resolve config, timeout, cwd, policy check, env, and command line for runners.

    Returns (error_result, config, resolved_timeout, resolved_cwd, process_env, args, use_shell).
    """
    config = shell_policy.get_shell_config()
    resolved_timeout = timeout or config.timeout
    resolved_cwd = _default_cwd(cwd) or config.working_directory

    allowed, reason = shell_policy.is_command_allowed(command)
    if not allowed:
        return (
            {
                "success": False,
                "error": f"Command not allowed: {reason}",
                "exit_code": -1,
            },
            config,
            resolved_timeout,
            resolved_cwd,
            {},
            command,
            True,
        )

    process_env = _build_process_env(env)
    args, use_shell = shell_policy._command_line(command, resolved_cwd)
    return None, config, resolved_timeout, resolved_cwd, process_env, args, use_shell


def _spawn_text_process(
    args: Union[str, List[str]],
    use_shell: bool,
    cwd: Optional[str],
    process_env: Dict[str, str],
) -> subprocess.Popen:
    """Spawn a subprocess with UTF-8 text pipes and isolated process group."""
    return subprocess.Popen(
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


def format_command_output(
    stdout: str,
    stderr: str,
    *,
    strip_colors: bool = False,
    max_output: Optional[int] = None,
) -> Tuple[str, str]:
    """Optionally strip ANSI escape codes and truncate stdout/stderr."""
    config = shell_policy.get_shell_config()
    if strip_colors or config.strip_colors:
        stdout = strip_ansi_codes(stdout)
        stderr = strip_ansi_codes(stderr)

    limit = config.max_output if max_output is None else max_output
    if len(stdout) > limit:
        stdout = stdout[:limit] + "\n... (truncated)"
    if len(stderr) > limit:
        stderr = stderr[:limit] + "\n... (truncated)"
    return stdout, stderr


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
    (
        error,
        config,
        resolved_timeout,
        resolved_cwd,
        process_env,
        args,
        use_shell,
    ) = _prepare_execution(command, timeout=timeout, cwd=cwd, env=env)
    if error is not None:
        return error

    try:
        process = _spawn_text_process(args, use_shell, resolved_cwd, process_env)
        try:
            stdout, stderr = process.communicate(timeout=resolved_timeout)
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
        stdout, stderr = format_command_output(
            stdout,
            stderr,
            strip_colors=strip_colors,
            max_output=config.max_output,
        )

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
            "error": f"Command timed out after {resolved_timeout} seconds",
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


def foreground_tail() -> List[str]:
    """The last few non-empty lines of the running foreground command (interactive mode)."""
    with _live_lock:
        return list(_live_tail)


def _show_live(chunk: str) -> None:
    line = strip_ansi_codes(chunk).rstrip()
    if line.strip():
        with _live_lock:
            _live_tail.append(line[:LIVE_LINE_CHARS])


def is_detachable() -> bool:
    """Whether foreground commands run in Ctrl+B detachable mode."""
    return _detachable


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
    (
        error,
        config,
        resolved_timeout,
        resolved_cwd,
        process_env,
        args,
        use_shell,
    ) = _prepare_execution(command, timeout=timeout, cwd=cwd)
    if error is not None:
        return error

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

    try:
        process = _spawn_text_process(args, use_shell, resolved_cwd, process_env)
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
    deadline = time.monotonic() + resolved_timeout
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
                    "error": f"Command timed out after {resolved_timeout} seconds",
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
    stdout, stderr = format_command_output(
        "".join(buffers["stdout"]),
        "".join(buffers["stderr"]),
        max_output=config.max_output,
    )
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
    error, _config, _timeout, resolved_cwd, process_env, args, use_shell = _prepare_execution(
        command, cwd=cwd, env=env
    )
    if error is not None:
        return {
            "success": False,
            "error": error["error"],
        }

    try:
        process_id = str(uuid4())[:8]
        log_path = Path(tempfile.gettempdir()) / f"joshu-bg-{process_id}.log"
        send_input: Optional[Callable[[bytes], None]] = None
        close_input: Optional[Callable[[], None]] = None
        terminal = interactive and os.name != "nt"
        if terminal:
            process, send_input, close_input = _start_in_terminal(
                args, use_shell, resolved_cwd, process_env, log_path
            )
        else:
            with open(log_path, "wb") as log:
                process = subprocess.Popen(
                    args,
                    shell=use_shell,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.PIPE if interactive else subprocess.DEVNULL,
                    cwd=resolved_cwd,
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


def _remove_log(info: ProcessInfo) -> None:
    if info.log_path is not None:
        try:
            info.log_path.unlink(missing_ok=True)
        except OSError:
            pass  # still open on Windows: removed at exit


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


__all__ = [
    "INPUT_SETTLE",
    "KEYS",
    "LIVE_LINE_CHARS",
    "LIVE_TAIL_LINES",
    "MAX_INPUT_WAIT",
    "MAX_WAIT_SECONDS",
    "NEW_GROUP",
    "ProcessInfo",
    "_ANSI_ESCAPE",
    "_background_processes",
    "_background_processes_lock",
    "_build_process_env",
    "_close_sink_locked",
    "_default_cwd",
    "_detach",
    "_detach_requested",
    "_detach_wake",
    "_detachable",
    "_foreground_running",
    "_kill_process_tree",
    "_live_lock",
    "_live_tail",
    "_prepare_execution",
    "_remove_log",
    "_show_live",
    "_spawn_text_process",
    "_start_in_terminal",
    "_wait_for_quiet",
    "_write_all",
    "foreground_running",
    "foreground_tail",
    "format_command_output",
    "get_process_status",
    "is_detachable",
    "list_background_processes",
    "peek_process_output",
    "read_process_output",
    "request_detach",
    "run_detachable",
    "run_shell_command",
    "running_background_count",
    "set_detachable",
    "start_background_process",
    "stop_background_process",
    "strip_ansi_codes",
    "wait_for_output",
]
