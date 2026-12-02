"""shell_sandbox.fail_if_unavailable: no sandbox, no shell commands."""

import pytest

from joshu.core import sandbox as sandbox_module
from joshu.core.sandbox import SandboxSettings, configure_shell_sandbox
from joshu.tools.shell_tool import (
    get_shell_config,
    run_shell_command_tool,
    set_shell_refusal,
    set_shell_sandbox,
)


@pytest.fixture(autouse=True)
def clean():
    yield
    set_shell_sandbox(None)
    set_shell_refusal(None)


def test_setting():
    assert SandboxSettings.from_config({}).fail_if_unavailable is False
    assert SandboxSettings.from_config({"fail_if_unavailable": True}).fail_if_unavailable


def test_missing_sandbox_refuses_commands(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_available", lambda name: False)

    box, auto_allow, warning = configure_shell_sandbox(
        {"mode": "auto", "fail_if_unavailable": True}, tmp_path
    )

    assert box is None and auto_allow is False
    assert "refused" in warning
    result = run_shell_command_tool("echo hi")
    assert result["success"] is False and "sandbox" in result["error"]
    assert run_shell_command_tool("echo hi", background=True)["success"] is False


def test_without_the_setting_commands_still_run_unsandboxed(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_available", lambda name: False)

    configure_shell_sandbox({"mode": "auto"}, tmp_path)

    assert get_shell_config().refusal is None
    assert run_shell_command_tool("echo hi")["success"] is True


def test_off_mode_ignores_it(tmp_path):
    box, _, warning = configure_shell_sandbox(
        {"mode": "off", "fail_if_unavailable": True}, tmp_path
    )

    assert box is None and warning is None
    assert get_shell_config().refusal is None


def test_a_later_working_setup_lifts_the_refusal(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox_module, "_available", lambda name: False)
    configure_shell_sandbox({"mode": "auto", "fail_if_unavailable": True}, tmp_path)

    configure_shell_sandbox({"mode": "off"}, tmp_path)

    assert get_shell_config().refusal is None


def test_the_user_is_not_asked_first(tmp_path, monkeypatch):
    from joshu.core.permissions import PermissionManager, PermissionMode

    monkeypatch.setattr(sandbox_module, "_available", lambda name: False)
    configure_shell_sandbox({"mode": "auto", "fail_if_unavailable": True}, tmp_path)
    manager = PermissionManager(
        PermissionMode.DEFAULT, approver=lambda r: pytest.fail("asked the user")
    )

    decision = manager.check("run_shell_command", {"command": "ls"}, True)

    assert decision.allowed is False and "fail_if_unavailable" in decision.reason


def test_an_invalid_setting_with_it_refuses_too(tmp_path):
    _, _, warning = configure_shell_sandbox({"mode": "nope", "fail_if_unavailable": True}, tmp_path)

    assert "Invalid" in warning
    assert get_shell_config().refusal is not None
