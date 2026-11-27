"""Tests for `joshu ide` CLI subcommands and `/ide` interactive slash command."""

from __future__ import annotations

import subprocess
import sys
from unittest.mock import AsyncMock, MagicMock, patch

from typer.testing import CliRunner

from joshu.commands.types import ErrorActionReturn, MessageActionReturn
from joshu.ui.cli import app


class TestIdeCliSubcommands:
    def setup_method(self):
        self.runner = CliRunner()

    def test_ide_help_lists_subcommands(self):
        result = self.runner.invoke(app, ["ide", "--help"])
        assert result.exit_code == 0, result.output
        for sub in ("status", "context", "enable", "disable", "install", "start", "serve"):
            assert sub in result.output

    def test_ide_status_cli(self):
        with patch(
            "joshu.commands.ide.ide_status",
            return_value=MessageActionReturn(message="IDE Status: none", message_type="info"),
        ) as mock_status:
            result = self.runner.invoke(app, ["ide", "status"])
        assert result.exit_code == 0, result.output
        assert "IDE Status: none" in result.output
        mock_status.assert_called_once()

    def test_ide_enable_and_disable_cli(self):
        with patch(
            "joshu.commands.ide.ide_enable",
            return_value=MessageActionReturn(
                message="IDE enabled on port 9001", message_type="success"
            ),
        ) as mock_enable:
            res_en = self.runner.invoke(app, ["ide", "enable"])
        assert res_en.exit_code == 0, res_en.output
        assert "9001" in res_en.output
        mock_enable.assert_called_once()

        with patch(
            "joshu.commands.ide.ide_disable",
            return_value=MessageActionReturn(message="IDE server stopped", message_type="info"),
        ) as mock_disable:
            res_dis = self.runner.invoke(app, ["ide", "disable"])
        assert res_dis.exit_code == 0, res_dis.output
        assert "stopped" in res_dis.output
        mock_disable.assert_called_once()

    def test_ide_error_exits_nonzero(self):
        with patch(
            "joshu.commands.ide.ide_status",
            return_value=ErrorActionReturn(error_message="boom", error_code="ERR"),
        ):
            result = self.runner.invoke(app, ["ide", "status"])
        assert result.exit_code == 1
        assert "boom" in result.output

    def test_ide_install_cli(self):
        with patch(
            "joshu.commands.ide.ide_install",
            return_value=MessageActionReturn(message="Installed", message_type="success"),
        ) as mock_install:
            result = self.runner.invoke(app, ["ide", "install"])
        assert result.exit_code == 0
        assert "Installed" in result.output
        mock_install.assert_called_once()

    def test_ide_serve_starts_and_stops_on_interrupt(self):
        fake_server = MagicMock()
        fake_server.is_running = False
        fake_server.config = MagicMock()
        fake_server.start = AsyncMock(return_value=43210)
        fake_server.stop = AsyncMock()

        with (
            patch("joshu.ide.server.get_ide_server", return_value=fake_server),
            patch("threading.Event.wait", side_effect=KeyboardInterrupt),
        ):
            result = self.runner.invoke(
                app, ["ide", "serve", "--host", "127.0.0.1", "--port", "43210"]
            )

        assert result.exit_code == 0, result.output
        assert "43210" in result.output
        fake_server.start.assert_awaited_once()
        fake_server.stop.assert_awaited_once()

    def test_cli_import_does_not_eagerly_import_ide(self):
        code = (
            "import sys\n"
            "import joshu.ui.cli\n"
            "assert 'joshu.ide' not in sys.modules, 'joshu.ide eagerly imported'\n"
            "assert 'joshu.commands.ide' not in sys.modules, 'joshu.commands.ide eagerly imported'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr


class TestIdeSlashCommand:
    def test_ide_in_command_registry_and_completer(self):
        from joshu.ui.interactive.command_registry import find_command
        from joshu.ui.interactive.completers import get_command_completer

        spec = find_command("/ide")
        assert spec is not None
        assert spec.name == "ide"

        completer = get_command_completer()
        if completer is not None:
            assert "ide" in completer.entries

    def test_slash_ide_dispatches_subcommands(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        from joshu.ui.interactive.interactive_mode import InteractiveMode

        with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
            im = InteractiveMode("test-model", sandbox=False, verbose=False)

        with patch(
            "joshu.commands.ide.handle_ide_command",
            return_value=MessageActionReturn(message="IDE ok", message_type="info"),
        ) as mock_handle:
            assert im.command_handler.handle_slash_command("/ide") is True
            mock_handle.assert_called_once_with("status", [])

            mock_handle.reset_mock()
            assert im.command_handler.handle_slash_command("/ide enable") is True
            mock_handle.assert_called_once_with("enable", [])

            mock_handle.reset_mock()
            assert im.command_handler.handle_slash_command("/ide disable") is True
            mock_handle.assert_called_once_with("disable", [])

    def test_ide_enable_and_disable_handlers(self):
        from joshu.commands.ide import handle_ide_command, ide_disable, ide_enable

        fake_server = MagicMock()
        fake_server.is_running = False
        fake_server.port = 55123
        fake_server.config = MagicMock()
        fake_server.start_sync = MagicMock(return_value=55123)
        fake_server.stop_sync = MagicMock()

        with patch("joshu.ide.server.get_ide_server", return_value=fake_server):
            res_en = ide_enable()
        assert isinstance(res_en, MessageActionReturn)
        assert "55123" in res_en.message

        fake_server.is_running = True
        with patch("joshu.ide.server.get_ide_server", return_value=fake_server):
            res_dis = ide_disable()
        assert isinstance(res_dis, MessageActionReturn)
        fake_server.stop_sync.assert_called_once()

        unknown = handle_ide_command("bogus")
        assert isinstance(unknown, MessageActionReturn)
        assert "status" in unknown.message.lower()
