"""Sandbox command lines: a new session, quoted profile paths, a non-root container, whole commands."""

import os

import pytest

from joshu.core.sandbox import (
    BubblewrapSandbox,
    DockerSandbox,
    SeatbeltSandbox,
    seatbelt_string,
)
from joshu.tools import shell_tool
from joshu.tools.shell_tool import _command_line, set_shell_sandbox


@pytest.fixture(autouse=True)
def no_sandbox_after():
    yield
    set_shell_sandbox(None)


def test_bubblewrap_starts_a_new_session(tmp_path):
    # Without it a sandboxed command can push input into the user's terminal (TIOCSTI)
    assert "--new-session" in BubblewrapSandbox(tmp_path).argv("ls")


def test_seatbelt_paths_are_escaped():
    assert seatbelt_string('/Users/me/a"b\\c') == '"/Users/me/a\\"b\\\\c"'


def test_seatbelt_profile_uses_the_escaped_workspace(tmp_path):
    profile = SeatbeltSandbox(tmp_path).profile()
    assert f"(subpath {seatbelt_string(str(tmp_path.resolve()))})" in profile


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="no user ids on Windows")
def test_docker_runs_as_the_current_user(tmp_path):
    argv = DockerSandbox(tmp_path).argv("ls")
    assert argv[argv.index("--user") + 1] == f"{os.getuid()}:{os.getgid()}"


def test_a_multi_line_command_reaches_the_sandbox_whole(tmp_path):
    set_shell_sandbox(DockerSandbox(tmp_path, image="alpine:3"))
    command = "echo one\necho two"

    args, use_shell = _command_line(command, None)

    # A list run without a shell: cmd.exe would run only the first line
    assert use_shell is False
    assert args[-1] == command


def test_a_single_line_command_still_uses_the_wrapped_line(tmp_path):
    set_shell_sandbox(DockerSandbox(tmp_path, image="alpine:3"))
    args, use_shell = _command_line("echo one", None)
    assert use_shell is True and isinstance(args, str)
    assert shell_tool.get_shell_config().sandbox is not None


# ------------------------------------------------------------- web search, A2A


def test_web_search_asks_first():
    import joshu.tools.implementations.web_search_tool  # noqa: F401
    from joshu.core.tool_registry import ToolRegistry

    # A query can carry project data out of the machine
    assert ToolRegistry().get_tool("web_search").requires_approval


def test_a2a_auto_mode_is_auto_not_bypass():
    from joshu.a2a.agent_runner import APPROVAL_MODES
    from joshu.core.permissions import PermissionMode

    assert APPROVAL_MODES["auto"] == PermissionMode.AUTO


def test_a2a_client_cannot_ask_for_bypass_unless_the_server_allows_it(tmp_path, monkeypatch):
    from joshu.a2a import agent_runner
    from joshu.a2a.task import AgentSettings
    from joshu.core.config import get_config_manager

    monkeypatch.setattr("joshu.mcp.startup.load_mcp_tools", lambda *a, **k: 0)
    events = []
    settings = AgentSettings(target_directory=str(tmp_path), approval_mode="bypass")
    runner = agent_runner.AgentTaskRunner("hi", settings, client_factory=lambda s: None)
    runner._emit = events.append

    runner._run_agent()

    assert events[-1][0] == "error" and "a2a_allow_bypass" in events[-1][1]

    get_config_manager().set("a2a_allow_bypass", True)
    try:
        assert agent_runner.permission_mode_for("bypass").value == "bypass"
    finally:
        get_config_manager().set("a2a_allow_bypass", False)
