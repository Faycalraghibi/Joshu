"""Commands that ask for input: run_shell_command(interactive=true) and bash_input."""

import os
import sys
import time

import pytest

from joshu.tools import shell_tool
from joshu.tools.shell_tool import (
    bash_input_tool,
    get_process_status,
    run_shell_command_tool,
    stop_background_process,
)

ASKER = (
    "name = input('name? ')\n"
    "print('hello ' + name, flush=True)\n"
    "answer = input('again? ')\n"
    "print('bye ' + answer, flush=True)\n"
)


@pytest.fixture
def asker(tmp_path):
    script = tmp_path / "asker.py"
    script.write_text(ASKER, encoding="utf-8")
    started = []
    yield (
        lambda: started.append(
            run_shell_command_tool(f'"{sys.executable}" -u "{script}"', interactive=True)
        )
        or started[-1]
    )
    for result in started:
        if result.get("process_id") in shell_tool._background_processes:
            stop_background_process(result["process_id"])


def wait_until(predicate, seconds=10):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_a_conversation_with_a_command(asker):
    started = asker()
    assert started["success"] and "bash_input" in started["message"]
    pid = started["process_id"]

    first = bash_input_tool(pid, "Ada", wait=5)
    second = bash_input_tool(pid, "now", wait=5)
    assert wait_until(lambda: shell_tool._background_processes[pid].process.poll() is not None)

    seen = first["output"] + second["output"] + get_process_status(pid)["output"]
    assert "hello Ada" in seen and "bye now" in seen
    assert get_process_status(pid)["exit_code"] == 0


def test_input_needs_an_interactive_command():
    started = run_shell_command_tool("echo hi", background=True)
    try:
        result = bash_input_tool(started["process_id"], "x")
        assert not result["success"] and "interactive=true" in result["error"]
    finally:
        stop_background_process(started["process_id"])


def test_unknown_process_and_ended_command(asker):
    assert "not found" in bash_input_tool("nope", "x")["error"]
    started = asker()
    pid = started["process_id"]
    shell_tool._background_processes[pid].process.kill()
    shell_tool._background_processes[pid].process.wait(5)

    assert "ended" in bash_input_tool(pid, "x")["error"]


def test_blocked_commands_cannot_be_typed(asker, monkeypatch):
    started = asker()
    monkeypatch.setattr(shell_tool, "is_command_allowed", lambda text: (False, "blocked"))

    result = bash_input_tool(started["process_id"], "rm -rf /")

    assert not result["success"] and "Input not allowed" in result["error"]


@pytest.mark.skipif(os.name != "nt", reason="pipes are the Windows fallback")
def test_on_windows_ctrl_d_ends_input_and_ctrl_c_is_refused(asker):
    pid = asker()["process_id"]

    assert "needs a terminal" in bash_input_tool(pid, key="ctrl_c")["error"]
    bash_input_tool(pid, key="ctrl_d", wait=5)
    assert wait_until(lambda: shell_tool._background_processes[pid].process.poll() is not None)
    assert get_process_status(pid)["exit_code"] != 0  # EOFError at input()


@pytest.mark.skipif(os.name == "nt", reason="pseudo-terminals are POSIX only")
def test_on_posix_the_command_has_a_terminal(tmp_path):
    started = run_shell_command_tool(
        f'"{sys.executable}" -c "import os,sys; print(\'tty\', os.isatty(0), flush=True); input()"',
        interactive=True,
    )
    pid = started["process_id"]
    try:
        assert shell_tool._background_processes[pid].terminal
        assert wait_until(
            lambda: "tty True"
            in shell_tool.peek_process_output(shell_tool._background_processes[pid])
        )
        bash_input_tool(pid, key="ctrl_c", wait=3)
        assert wait_until(lambda: shell_tool._background_processes[pid].process.poll() is not None)
    finally:
        stop_background_process(pid)
