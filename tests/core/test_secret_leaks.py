"""Joshu's own keys stay out of commands, logs, the model and the files it edits."""

import logging
import os
import sys
from types import SimpleNamespace

import pytest

from joshu.core import secrets
from joshu.core.secrets import child_environment, mask_secrets, sensitive_reason
from joshu.tools import filesystem_tools
from joshu.tools.edit_tools import multi_edit_tool
from joshu.tools.filesystem_tools import replace_tool, write_file_tool
from joshu.tools.shell_tool import run_shell_command

SHELL = "run_shell_command"


@pytest.fixture(autouse=True)
def forget_loaded(monkeypatch):
    monkeypatch.setattr(secrets, "_loaded_variables", set())


# ------------------------------------------------------- keys Joshu loaded itself


def test_keys_joshu_loaded_are_not_given_to_commands(monkeypatch):
    monkeypatch.setenv("MY_SHELL_TOKEN", "from-the-users-shell")
    before = dict(os.environ)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-loaded-by-joshu")
    monkeypatch.setenv("JOSHU_MODEL", "fast")
    secrets.note_loaded_variables(before)

    env = child_environment()

    assert "NVIDIA_API_KEY" not in env
    assert env["MY_SHELL_TOKEN"] == "from-the-users-shell"  # the user's own environment
    assert env["JOSHU_MODEL"] == "fast"  # not a secret


def test_a2a_token_is_not_given_to_commands(monkeypatch):
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "server-token")
    assert "JOSHU_A2A_TOKEN" not in child_environment()


def test_load_environment_marks_the_keys_it_loads(tmp_path, monkeypatch):
    from joshu.core.credentials import load_environment

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PROJECT_API_KEY", raising=False)
    (tmp_path / ".env").write_text("PROJECT_API_KEY=abc123def456\n", encoding="utf-8")

    load_environment()

    try:
        assert os.environ["PROJECT_API_KEY"] == "abc123def456"  # Joshu can use it
        assert "PROJECT_API_KEY" not in child_environment()
    finally:
        os.environ.pop("PROJECT_API_KEY", None)


def test_shell_command_does_not_see_a_loaded_key(monkeypatch):
    before = dict(os.environ)
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-should-not-leak")
    secrets.note_loaded_variables(before)

    code = "import os; print(os.environ.get('NVIDIA_API_KEY', 'unset'))"
    result = run_shell_command(f'"{sys.executable}" -c "{code}"')

    assert "nvapi-should-not-leak" not in result.get("stdout", "")
    assert "unset" in result.get("stdout", "")


# ------------------------------------------- commands that print a secret variable


@pytest.mark.parametrize(
    "command",
    [
        "printenv NVIDIA_API_KEY",
        "echo $OPENAI_API_KEY",
        "echo ${GITHUB_TOKEN}",
        "Write-Output $env:OPENAI_API_KEY",
        "echo %NVIDIA_API_KEY%",
        "python -c \"import os; print(os.environ['OPENAI_API_KEY'])\"",
        'node -e "console.log(process.env.STRIPE_SECRET)"',
    ],
)
def test_printing_a_secret_variable_asks(command):
    assert sensitive_reason(SHELL, {"command": command}) is not None


@pytest.mark.parametrize(
    "command",
    ["echo $HOME", "echo %PATH%", "printenv PATH", "echo $env:USERPROFILE", "git status"],
)
def test_ordinary_variables_do_not_ask(command):
    assert sensitive_reason(SHELL, {"command": command}) is None


# ------------------------------------------------------------------- masking


@pytest.mark.parametrize(
    "secret",
    [
        "sk_live_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
        "rk_live_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
        "sk_test_" + "a1B2c3D4e5F6g7H8i9J0k1L2",
        "glpat-" + "a1B2c3D4e5F6g7H8i9J0",
        "npm_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
        "gsk_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0u1V2w3X4y5Z6",
        "xai-" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0",
        "ya29." + "a0AfB_byC1d2E3f4G5h6I7j8K9l0M1n2",
    ],
)
def test_more_key_formats_are_masked(secret):
    assert secret not in mask_secrets(f"value: {secret}\n")


def test_bearer_tokens_are_masked():
    text = "Authorization: Bearer abcDEF123456ghiJKL789mno"
    masked = mask_secrets(text)
    assert "abcDEF123456ghiJKL789mno" not in masked and "Bearer" in masked


def test_passwords_in_urls_are_masked():
    masked = mask_secrets("DATABASE_URL=postgres://app:s3cretPass@db.example.com:5432/app")
    assert "s3cretPass" not in masked
    assert "db.example.com" in masked


def test_letters_only_passwords_are_masked():
    assert "correcthorse" not in mask_secrets("DB_PASSWORD=correcthorse")


def test_code_reading_a_password_is_not_masked():
    line = 'password = os.environ["DB_PASSWORD"]'
    assert mask_secrets(line) == line


# --------------------------------------------------------------------- logging


def test_tool_arguments_are_not_logged_with_secrets(caplog):
    from joshu.core.tool_executor import ToolExecutor

    tool = SimpleNamespace(enabled=True, function=lambda **kwargs: "ok")
    executor = ToolExecutor(SimpleNamespace(get_tool=lambda name: tool))
    key = "nvapi-" + "A" * 40

    with caplog.at_level(logging.DEBUG):
        executor.execute_tool("echo", {"text": key})

    assert key not in caplog.text


# ---------------------------------------- masked text never replaces a real secret


@pytest.fixture
def workspace(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def test_write_file_refuses_to_save_a_redaction_marker(workspace):
    config = workspace / "settings.py"
    config.write_text('API_KEY = "abc123def456ghi"\n', encoding="utf-8")

    result = write_file_tool("settings.py", 'API_KEY = "[redacted]"\nDEBUG = True\n')

    assert not result["success"] and "redacted" in result["error"]
    assert "abc123def456ghi" in config.read_text(encoding="utf-8")


def test_replace_refuses_to_add_a_redaction_marker(workspace):
    (workspace / "app.py").write_text("x = 1\n", encoding="utf-8")

    result = replace_tool("app.py", "x = 1", 'x = 1\nTOKEN = "[redacted GitHub token]"')

    assert not result["success"] and "redacted" in result["error"]


def test_multi_edit_refuses_to_add_a_redaction_marker(workspace):
    (workspace / "app.py").write_text("x = 1\n", encoding="utf-8")

    result = multi_edit_tool(
        "app.py", [{"old_string": "x = 1", "new_string": "KEY = '[redacted NVIDIA key]'"}]
    )

    assert not result["success"] and "redacted" in result["error"]


def test_a_marker_already_in_the_file_can_stay(workspace):
    (workspace / "notes.md").write_text("Shown as [redacted] in logs.\n", encoding="utf-8")

    result = replace_tool("notes.md", "in logs", "in logs and sessions")

    assert result["success"]
