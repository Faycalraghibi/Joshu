"""
Tests for IDE Server.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock

from joshu.ide.server import DiffProposal, IdeContext, IDEServer, ServerConfig


class TestIdeContext:
    """Tests for IdeContext dataclass."""

    def test_default_values(self):
        """Should have sensible defaults."""
        ctx = IdeContext()
        assert ctx.workspace_path == ""
        assert ctx.recent_files == []
        assert ctx.active_file is None
        assert ctx.selected_text == ""

    def test_to_dict(self):
        """Should serialize to dictionary."""
        ctx = IdeContext(
            workspace_path="/test/workspace",
            active_file="/test/file.py",
            cursor_line=10,
            cursor_column=5,
            selected_text="hello",
        )

        data = ctx.to_dict()

        assert data["workspace_path"] == "/test/workspace"
        assert data["active_file"] == "/test/file.py"
        assert data["cursor_position"]["line"] == 10
        assert data["cursor_position"]["column"] == 5
        assert data["selected_text"] == "hello"


class TestServerConfig:
    """Tests for ServerConfig."""

    def test_default_host(self):
        """Should default to localhost."""
        config = ServerConfig()
        assert config.host == "127.0.0.1"

    def test_default_port_is_zero(self):
        """Should default to port 0 for dynamic assignment."""
        config = ServerConfig()
        assert config.port == 0

    def test_generates_token(self):
        """Should auto-generate a token."""
        config = ServerConfig()
        assert config.token is not None
        assert len(config.token) > 20


class TestIDEServer:
    """Tests for IDEServer."""

    def test_initialization(self):
        """Should initialize with default config."""
        server = IDEServer()
        assert server.config is not None
        assert server.is_running is False
        assert server.port == 0

    def test_custom_config(self):
        """Should accept custom config."""
        config = ServerConfig(port=8080, workspace_path="/custom")
        server = IDEServer(config=config)
        assert server.config.port == 8080
        assert server.config.workspace_path == "/custom"

    def test_context_update(self):
        """Should update context from data."""
        server = IDEServer()

        server._update_context(
            {
                "workspace_path": "/test",
                "active_file": "main.py",
                "cursor_position": {"line": 5, "column": 10},
                "selected_text": "def foo():",
            }
        )

        assert server.context.workspace_path == "/test"
        assert server.context.active_file == "main.py"
        assert server.context.cursor_line == 5
        assert server.context.cursor_column == 10
        assert server.context.selected_text == "def foo():"

    def test_context_limits_recent_files(self):
        """Should limit recent files to 10."""
        server = IDEServer()

        server._update_context({"recent_files": [{"path": f"file{i}.py"} for i in range(20)]})

        assert len(server.context.recent_files) == 10

    def test_context_limits_selected_text(self):
        """Should limit selected text to 16KB."""
        server = IDEServer()
        long_text = "x" * 20000

        server._update_context({"selected_text": long_text})

        assert len(server.context.selected_text) == 16384

    def test_event_callbacks(self):
        """Should call callbacks on events."""
        server = IDEServer()
        callback = MagicMock()
        server.on("context_update", callback)

        server._update_context({"workspace_path": "/test"})

        callback.assert_called_once()

    def test_accept_diff(self):
        """Should update proposal status on accept."""
        server = IDEServer()
        proposal = DiffProposal(
            proposal_id="test123",
            file_path="/test.py",
            original_content="old",
            proposed_content="new",
        )
        server.proposals["test123"] = proposal

        server._accept_diff("test123")

        assert server.proposals["test123"].status == "accepted"

    def test_reject_diff(self):
        """Should update proposal status on reject."""
        server = IDEServer()
        proposal = DiffProposal(
            proposal_id="test123",
            file_path="/test.py",
            original_content="old",
            proposed_content="new",
        )
        server.proposals["test123"] = proposal

        server._reject_diff("test123")

        assert server.proposals["test123"].status == "rejected"

    def test_write_server_info(self, tmp_path, monkeypatch):
        """Should write server info file."""
        monkeypatch.setattr("joshu.ide.server.tempfile.gettempdir", lambda: str(tmp_path))
        server = IDEServer()
        server._port = 12345
        server.config.workspace_path = "/test"

        server._write_server_info()

        files = list(tmp_path.glob("joshu-ide-server-*-12345.json"))
        assert len(files) == 1
        data = json.loads(files[0].read_text(encoding="utf-8"))
        assert data["port"] == 12345
        assert data["workspace_path"] == "/test"

    def test_write_server_info_creates_file_with_0600_mode(self, tmp_path, monkeypatch):
        """Should create the token file with mode 0o600 from the start."""
        import os

        monkeypatch.setattr("joshu.ide.server.tempfile.gettempdir", lambda: str(tmp_path))
        calls = []
        real_open = os.open

        def spy_open(path, flags, mode=0o777, *args, **kwargs):
            calls.append((path, flags, mode))
            return real_open(path, flags, mode, *args, **kwargs)

        monkeypatch.setattr("joshu.ide.server.os.open", spy_open)

        server = IDEServer(ServerConfig(workspace_path="/test"))
        server._port = 12345
        server._write_server_info()

        assert len(calls) == 1
        path, flags, mode = calls[0]
        assert mode == 0o600
        assert flags & os.O_CREAT
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        assert data["port"] == 12345
        assert data["token"] == server.config.token

    def test_start_uses_configured_port_when_nonzero(self, tmp_path, monkeypatch):
        """Should bind config.port when it is not 0."""
        import asyncio
        import socket

        monkeypatch.setattr("joshu.ide.server.tempfile.gettempdir", lambda: str(tmp_path))
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            free_port = sock.getsockname()[1]

        server = IDEServer(ServerConfig(host="127.0.0.1", port=free_port))
        try:
            bound_port = asyncio.run(server.start())
            assert bound_port == free_port
            assert server.port == free_port
        finally:
            asyncio.run(server.stop())
