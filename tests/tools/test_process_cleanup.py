"""Shell commands: timeouts and kill_bash stop the whole process tree, logs are removed."""

import sys
import time

import pytest

from joshu.tools import shell_tool
from joshu.tools.shell_tool import (
    run_shell_command,
    run_shell_command_tool,
    start_background_process,
    stop_background_process,
)

PARENT = """import subprocess, sys, time
subprocess.Popen([sys.executable, sys.argv[1], sys.argv[2]])
time.sleep(60)
"""
CHILD = """import sys, time
while True:
    with open(sys.argv[1], "a") as f:
        f.write("x")
    time.sleep(0.1)
"""


def ticker(marker):
    """A command whose process starts a child that keeps writing to `marker`."""
    folder = marker.parent
    (folder / "parent.py").write_text(PARENT, encoding="utf-8")
    (folder / "child.py").write_text(CHILD, encoding="utf-8")
    return f'"{sys.executable}" "{folder / "parent.py"}" "{folder / "child.py"}" "{marker}"'


def grows(path, wait=0.6):
    before = path.stat().st_size if path.exists() else 0
    time.sleep(wait)
    after = path.stat().st_size if path.exists() else 0
    return after > before


def test_a_timeout_stops_the_children_and_returns(tmp_path):
    marker = tmp_path / "tick.txt"
    started = time.monotonic()

    result = run_shell_command(ticker(marker), timeout=2)

    assert "timed out" in result.get("error", "")
    assert time.monotonic() - started < 15  # not held by the child's open pipes
    time.sleep(0.5)
    assert not grows(marker)


def test_kill_bash_stops_the_children_and_removes_the_log(tmp_path):
    marker = tmp_path / "tick.txt"
    started = start_background_process(ticker(marker))
    process_id = started["process_id"]
    deadline = time.monotonic() + 10
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    log = shell_tool._background_processes[process_id].log_path

    stop_background_process(process_id)

    time.sleep(0.5)
    assert not grows(marker)
    assert not log.exists()


def test_the_model_cannot_set_an_unbounded_timeout(monkeypatch):
    seen = {}

    def fake_run(command, timeout=None, cwd=None, **kwargs):
        seen["timeout"] = timeout
        return {"success": True, "stdout": "", "stderr": "", "exit_code": 0}

    monkeypatch.setattr(shell_tool, "run_shell_command", fake_run)
    monkeypatch.setattr(shell_tool, "run_detachable", fake_run)
    run_shell_command_tool("echo hi", timeout=10**6)

    assert seen["timeout"] == shell_tool.MAX_TIMEOUT


def test_run_detachable_starts_new_process_group(monkeypatch):
    seen_kwargs = {}

    class FakeProc:
        pid = 12345
        returncode = 0
        stdout = iter([])
        stderr = iter([])

        def __init__(self):
            import io

            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return 0

    def fake_popen(args, **kwargs):
        seen_kwargs.update(kwargs)
        return FakeProc()

    monkeypatch.setattr(shell_tool, "NEW_GROUP", {"start_new_session": True})
    monkeypatch.setattr(shell_tool.subprocess, "Popen", fake_popen)

    result = shell_tool.run_detachable("echo hi", timeout=5)
    assert result["success"] is True
    assert seen_kwargs.get("start_new_session") is True


def test_kill_process_tree_never_kills_own_process_group(monkeypatch):
    import signal

    killed_pg = []
    killed_proc = []

    class FakeProc:
        pid = 99999

        def kill(self):
            killed_proc.append(self.pid)

    monkeypatch.setattr(shell_tool.os, "name", "posix")
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(shell_tool.os, "getpgid", lambda pid: 4242, raising=False)
    monkeypatch.setattr(shell_tool.os, "getpgrp", lambda: 4242, raising=False)
    monkeypatch.setattr(
        shell_tool.os, "killpg", lambda pgid, sig: killed_pg.append((pgid, sig)), raising=False
    )

    shell_tool._kill_process_tree(FakeProc())
    assert killed_pg == []
    assert killed_proc == [99999]


@pytest.fixture(autouse=True)
def stop_leftovers():
    yield
    for process_id in list(shell_tool._background_processes):
        stop_background_process(process_id)
