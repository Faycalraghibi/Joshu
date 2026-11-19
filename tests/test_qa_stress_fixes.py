"""Tests for Live QA stress findings (stdout purity, status/doctor CLI, fail-fast before MCP, clean IDE status)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from joshu.core.llm_client import LLMError
from joshu.ui.cli import app


def test_load_from_mcp_json_emits_no_stdout(tmp_path, monkeypatch, capsys):
    from joshu.mcp.registry import MCPServerRegistry
    from joshu.ui.cli_handlers import mcp_handler

    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text(
        json.dumps({"mcpServers": {"demo": {"command": "echo", "args": ["hi"]}}}),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mcp_handler, "console", Console(force_terminal=False))

    registry = MCPServerRegistry()
    registry._servers.clear()

    # Point project mcp.json lookup to a non-existent path so tmp_path/mcp.json is loaded
    with patch("pathlib.Path.home", return_value=tmp_path / "nohome"):
        orig_exists = type(mcp_file).exists

        def selective_exists(self):
            if self.name == "mcp.json" and self != mcp_file:
                return False
            return orig_exists(self)

        with patch.object(type(mcp_file), "exists", selective_exists):
            loaded = mcp_handler._load_from_mcp_json(registry)

    assert loaded == 1
    captured = capsys.readouterr()
    assert captured.out == "", f"Unexpected stdout during mcp.json load: {captured.out!r}"


def test_joshu_status_and_doctor_cli_subcommands():
    runner = CliRunner()
    with patch("joshu.ui.cli.execute_agent_prompt") as mock_agent:
        res_status = runner.invoke(app, ["status"])
        assert res_status.exit_code == 0, res_status.output
        assert "Joshu" in res_status.output
        assert "Provider" in res_status.output

        res_doctor = runner.invoke(app, ["doctor", "--offline"])
        assert res_doctor.exit_code == 0, res_doctor.output
        assert "Python" in res_doctor.output

    mock_agent.assert_not_called()


def test_create_console_agent_validates_client_before_mcp():
    from joshu.ui.agent_ui import create_console_agent

    with (
        patch("joshu.core.agent.create_chat_client", side_effect=LLMError("bad api key")),
        patch("joshu.mcp.startup.load_mcp_tools") as mock_mcp,
    ):
        with pytest.raises(LLMError, match="bad api key"):
            create_console_agent(model="bad-model", provider="openai", quiet=True)

    mock_mcp.assert_not_called()


def test_ide_status_has_no_raw_markdown_syntax():
    from joshu.commands.ide import ide_status

    with patch("joshu.commands.ide.discover_ide_servers", return_value=[]):
        res_empty = ide_status()
    assert "**" not in res_empty.message
    assert "`" not in res_empty.message
    assert "No IDE servers running" in res_empty.message

    srv = MagicMock(port=8080, workspace_path="/workspace")
    srv.is_alive.return_value = True
    with patch("joshu.commands.ide.discover_ide_servers", return_value=[srv]):
        res_running = ide_status()
    assert "**" not in res_running.message
    assert "`" not in res_running.message
    assert "8080" in res_running.message


def test_create_console_agent_does_not_print_mcp_registered_to_stdout(tmp_path, monkeypatch):
    from joshu.core.llm_client import AssistantTurn
    from joshu.ui.agent_ui import create_console_agent

    monkeypatch.chdir(tmp_path)

    class _FakeClient:
        model = "fake"

        def complete(self, messages, tools=None, **kwargs):
            return AssistantTurn(content="ok")

    rec_console = Console(record=True)

    def fake_load_mcp(report=None, **kwargs):
        if report is not None:
            report("[MCP] Registered 5 tools from MCP servers")
        return 5

    with (
        patch("joshu.core.agent.create_chat_client", return_value=_FakeClient()),
        patch("joshu.mcp.startup.load_mcp_tools", side_effect=fake_load_mcp),
    ):
        create_console_agent(interactive=False, quiet=False, console=rec_console)

    assert "[MCP]" not in rec_console.export_text()
