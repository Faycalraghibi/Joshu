"""`joshu -p ...`, `joshu -c`, `joshu --resume id` work without naming a subcommand."""

import sys
from unittest.mock import patch

import pytest

from joshu.ui import cli


def routed(monkeypatch, *args):
    monkeypatch.setattr("sys.argv", ["joshu", *args])
    with patch.object(cli, "app") as app:
        cli.main()
    app.assert_called_once()
    return sys.argv[1:]


@pytest.mark.parametrize(
    "args, expected",
    [
        (["-c"], ["interactive", "-c"]),
        (["--continue"], ["interactive", "--continue"]),
        (["--resume", "abc123"], ["interactive", "--resume", "abc123"]),
        (["-m", "fast"], ["interactive", "-m", "fast"]),
        (["-p", "list the TODOs"], ["run", "-p", "list the TODOs"]),
        (
            ["--print", "hi", "--output-format", "json"],
            ["run", "--print", "hi", "--output-format", "json"],
        ),
        (["-c", "now add tests"], ["run", "-c", "now add tests"]),
        (
            ["--permission-mode", "plan", "how is auth done?"],
            ["run", "--permission-mode", "plan", "how is auth done?"],
        ),
    ],
)
def test_options_without_a_subcommand(monkeypatch, args, expected):
    assert routed(monkeypatch, *args) == expected


@pytest.mark.parametrize("args", [["--help"], ["-h"], ["--version"], ["-v"]])
def test_top_level_options_stay(monkeypatch, args):
    assert routed(monkeypatch, *args) == args


# ------------------------------------------------- /permissions and ask mode /model


@pytest.fixture
def mode(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    monkeypatch.chdir(tmp_path)
    from joshu.ui.interactive import InteractiveMode

    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        instance = InteractiveMode("test-model", sandbox=False, verbose=False)
    instance._show_message = MagicMock()
    return instance


def test_permissions_mode_is_saved(mode):
    with patch.object(mode.config_manager, "save_config") as save:
        mode.command_handler.handle_slash_command("/permissions accept_edits")
    assert mode.config_manager.get("permission_mode") == "accept_edits"
    save.assert_called_once()


def test_ask_mode_uses_the_model_chosen_with_slash_model(mode, monkeypatch):
    from joshu.ui.interactive.modes import AskModeHandler

    handler = AskModeHandler(mode)
    created = []

    class Client:
        def __init__(self, model):
            self.model = model

        def complete(self, messages, **kwargs):
            from types import SimpleNamespace

            return SimpleNamespace(content=f"answer from {self.model}")

    def create(model):
        created.append(model)
        return Client(model)

    monkeypatch.setattr("joshu.core.llm_client.create_chat_client", create)
    handler._get_llm_response("system", "q1", [])
    mode.model = "other-model"
    handler._get_llm_response("system", "q2", [])

    assert created == ["test-model", "other-model"]


def test_examples_do_not_claim_a_command_is_blocked():
    import io
    from contextlib import redirect_stdout

    from rich.console import Console

    from joshu.ui.cli_handlers import commands as cli_commands

    buffer = io.StringIO()
    with (
        redirect_stdout(buffer),
        patch.object(cli_commands, "console", Console(file=buffer, width=200), create=True),
    ):
        cli_commands.handle_examples()
    text = buffer.getvalue()
    assert "Will be blocked" not in text
    assert "--interactive" not in text
