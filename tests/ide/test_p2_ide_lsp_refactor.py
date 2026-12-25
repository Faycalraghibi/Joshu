"""Phase 2 refactor tests: unified IDE schemas, retired DiffManager, CLI wording, and LSP sync."""

from __future__ import annotations

import importlib
import threading
from unittest.mock import patch

import httpx
import pytest

import joshu.ide as ide_pkg
import joshu.ide.schemas as ide_schemas
import joshu.ide.server as ide_server
from joshu.commands.ide import ide_context, ide_status
from joshu.core.lsp import LSPClient, _normalize_uri, path_to_uri
from joshu.ide.client import IDEClient
from joshu.ide.discovery import IDEServerInfo
from joshu.ide.schemas import CursorPosition, DiffProposal, FileInfo, IdeContext
from joshu.ide.server import IDEServer, ServerConfig


class TestUnifiedIdeSchemas:
    """Single source of truth for IdeContext and DiffProposal and retirement of dead exports."""

    def test_single_source_of_truth_classes(self):
        assert ide_server.IdeContext is ide_schemas.IdeContext
        assert ide_server.DiffProposal is ide_schemas.DiffProposal
        assert ide_pkg.IdeContext is ide_schemas.IdeContext
        assert ide_pkg.DiffProposal is ide_schemas.DiffProposal

    def test_dead_diff_manager_and_diff_action_retired(self):
        assert not hasattr(ide_schemas, "DiffAction")
        assert not hasattr(ide_pkg, "DiffAction")
        assert not hasattr(ide_pkg, "DiffManager")
        assert not hasattr(ide_pkg, "get_diff_manager")
        with pytest.raises(ModuleNotFoundError):
            importlib.import_module("joshu.ide.diff_manager")

    def test_ide_context_round_trip_matches_vscode_extension_payload(self):
        # Exact payload shape sent by packages/vscode-joshu-companion/src/extension.ts
        vscode_payload = {
            "workspace_path": "/workspace/joshu",
            "recent_files": [
                {"path": "/workspace/joshu/app.py", "language": "python", "is_active": True},
                {"path": "/workspace/joshu/util.py", "language": "", "is_active": False},
            ],
            "active_file": "/workspace/joshu/app.py",
            "cursor_position": {"line": 42, "column": 7},
            "selected_text": "return 42",
        }

        ctx = IdeContext.from_dict(vscode_payload)
        assert ctx.workspace_path == "/workspace/joshu"
        assert ctx.active_file == "/workspace/joshu/app.py"
        assert ctx.cursor_position == CursorPosition(line=42, column=7)
        assert ctx.cursor_line == 42
        assert ctx.cursor_column == 7
        assert ctx.selected_text == "return 42"
        assert ctx.recent_files == [
            FileInfo(path="/workspace/joshu/app.py", language="python", is_active=True),
            FileInfo(path="/workspace/joshu/util.py", language="", is_active=False),
        ]

        serialized = ctx.to_dict()
        for key, value in vscode_payload.items():
            assert serialized[key] == value

        round_tripped = IdeContext.from_dict(serialized)
        assert round_tripped == ctx

    def test_ide_context_handles_no_active_editor_payload(self):
        # extension.ts sends active_file: null, cursor_position: null when no editor is active
        payload = {
            "workspace_path": "/workspace/joshu",
            "recent_files": [],
            "active_file": None,
            "cursor_position": None,
            "selected_text": "",
        }

        ctx = IdeContext.from_dict(payload)
        assert ctx.active_file is None
        assert ctx.cursor_position is None
        assert ctx.cursor_line == 0
        assert ctx.cursor_column == 0

        serialized = ctx.to_dict()
        assert serialized["active_file"] is None
        assert serialized["cursor_position"] is None
        assert IdeContext.from_dict(serialized) == ctx

    def test_ide_server_and_client_http_context_round_trip(self, tmp_path, monkeypatch):
        monkeypatch.setattr("joshu.ide.server.tempfile.gettempdir", lambda: str(tmp_path))
        server = IDEServer(ServerConfig(workspace_path=str(tmp_path)))
        port = server.start_sync()
        try:
            vscode_payload = {
                "workspace_path": str(tmp_path),
                "recent_files": [
                    {"path": str(tmp_path / "main.py"), "language": "python", "is_active": True}
                ],
                "active_file": str(tmp_path / "main.py"),
                "cursor_position": {"line": 12, "column": 4},
                "selected_text": "def hello(): pass",
            }
            headers = {"Authorization": f"Bearer {server.config.token}"}
            resp = httpx.post(
                f"http://127.0.0.1:{port}/context", json=vscode_payload, headers=headers
            )
            assert resp.status_code == 200

            client = IDEClient(
                server_info=IDEServerInfo(
                    port=port,
                    token=server.config.token,
                    workspace_path=str(tmp_path),
                    pid=0,
                    info_file=tmp_path / "info.json",
                )
            )
            fetched = client.get_context()
            assert fetched is not None
            assert fetched == IdeContext.from_dict(vscode_payload)
            assert fetched.cursor_line == 12
            assert fetched.cursor_column == 4
        finally:
            server.stop_sync()

    def test_diff_proposal_wire_format_and_server_event_tracking(self, tmp_path, monkeypatch):
        monkeypatch.setattr("joshu.ide.server.tempfile.gettempdir", lambda: str(tmp_path))
        server = IDEServer(ServerConfig(workspace_path=str(tmp_path)))

        proposal = server.propose(
            file_path="/workspace/app.py",
            original="x = 1\n",
            proposed="x = 2\n",
            description="Update x",
        )
        # Schema stays pure data without runtime threading primitives
        assert not hasattr(proposal, "decided")

        summary = proposal.summary()
        assert set(summary.keys()) == {"proposal_id", "file_path", "description", "status"}
        assert summary["status"] == "pending"

        wire = proposal.to_dict()
        assert set(wire.keys()) == {
            "proposal_id",
            "file_path",
            "description",
            "status",
            "original_content",
            "proposed_content",
        }
        assert DiffProposal.from_dict(wire) == proposal

        # Server wait / accept still coordinates via _proposal_events
        result_holder = []
        waiter = threading.Thread(
            target=lambda: result_holder.append(server.wait(proposal, timeout=2.0))
        )
        waiter.start()
        assert server._accept_diff(proposal.proposal_id) is True
        waiter.join(timeout=2.0)
        assert result_holder == ["accepted"]

        # Pruning old decided proposals also cleans up _proposal_events
        for i in range(25):
            p = server.propose(f"/f{i}.py", "a", "b")
            server.cancel(p)
        server.propose("/latest.py", "a", "b")
        assert len(server._proposal_events) == len(server.proposals)


class TestIdeCliGuidanceConsistency:
    """ide_status and ide_context should give consistent server start guidance."""

    @patch("joshu.commands.ide.discover_ide_servers", return_value=[])
    @patch("joshu.commands.ide.get_ide_client", return_value=None)
    def test_status_and_context_both_recommend_joshu_ide_serve(self, _mock_client, _mock_discover):
        status_res = ide_status()
        context_res = ide_context()
        assert "joshu ide serve" in status_res.message
        assert "joshu ide serve" in context_res.message
        assert "joshu ide start" not in status_res.message
        assert "joshu ide start" not in context_res.message


class TestLspSyncDeduplication:
    """LSPClient.diagnostics() and sync() share _sync_document without duplicating sync logic."""

    def test_push_diagnostics_uses_sync_document_and_clears_timestamp_before_notify(self, tmp_path):
        target = tmp_path / "mod.py"
        target.write_text("x = 1\n", encoding="utf-8")

        client = LSPClient(["fake-lsp"], tmp_path, "python")
        client._alive = True
        client._supports_pull_diagnostics = False

        uri = _normalize_uri(path_to_uri(target))
        events = []

        def fake_notify(method, params):
            # Verify _diagnostics_at was cleared BEFORE didOpen / didChange was sent
            if method in ("textDocument/didOpen", "textDocument/didChange"):
                events.append((method, uri in client._diagnostics_at))
                # Simulate an immediate push publishDiagnostics arriving during notify
                with client._cond:
                    client._diagnostics[uri] = [
                        {
                            "range": {"start": {"line": 0, "character": 0}},
                            "severity": 1,
                            "message": f"from-{method}",
                        }
                    ]
                    client._diagnostics_at[uri] = 0.0  # already settled past DIAGNOSTICS_SETTLE
                    client._cond.notify_all()
            else:
                events.append((method, uri in client._diagnostics_at))

        client.notify = fake_notify  # type: ignore[method-assign]

        # 1. Initial call: didOpen sent after clearing _diagnostics_at
        first = client.diagnostics(target, "python", timeout=1.0)
        assert [d.message for d in first] == ["from-textDocument/didOpen"]
        assert events == [("textDocument/didOpen", False)]

        # 2. Unchanged file: cached fast path sends no notifications and keeps _diagnostics_at
        events.clear()
        second = client.diagnostics(target, "python", timeout=1.0)
        assert [d.message for d in second] == ["from-textDocument/didOpen"]
        assert events == []
        assert uri in client._diagnostics_at

        # 3. Modified file: clears _diagnostics_at before didChange, then sends didSave
        target.write_text("x = 2\n", encoding="utf-8")
        third = client.diagnostics(target, "python", timeout=1.0)
        assert [d.message for d in third] == ["from-textDocument/didChange"]
        assert events == [
            ("textDocument/didChange", False),
            ("textDocument/didSave", True),
        ]

    def test_pull_diagnostics_and_sync_share_sync_document(self, tmp_path):
        target = tmp_path / "mod.py"
        target.write_text("x = 1\n", encoding="utf-8")

        client = LSPClient(["fake-lsp"], tmp_path, "python")
        client._alive = True
        client._supports_pull_diagnostics = True

        uri = _normalize_uri(path_to_uri(target))
        notified = []
        requests = []

        client.notify = lambda method, params: notified.append(method)  # type: ignore[method-assign]

        def fake_request(method, params, timeout=1.0):
            requests.append(method)
            if len(requests) == 1:
                return {
                    "kind": "full",
                    "items": [
                        {
                            "range": {"start": {"line": 0, "character": 2}},
                            "severity": 1,
                            "message": "pull-err",
                        }
                    ],
                }
            return {"kind": "unchanged"}

        client.request = fake_request  # type: ignore[method-assign]

        # sync() opens document without clearing existing _diagnostics_at
        client._diagnostics_at[uri] = 123.0
        assert client.sync(target, "python") == uri
        assert notified == ["textDocument/didOpen"]
        assert client._diagnostics_at[uri] == 123.0

        # First pull diagnostics on already-synced doc with no cached diagnostics yet -> requests pull
        diags1 = client.diagnostics(target, "python", timeout=1.0)
        assert [d.message for d in diags1] == ["pull-err"]
        assert requests == ["textDocument/diagnostic"]

        # Unchanged file with cached diagnostics -> returns cached without another request
        diags2 = client.diagnostics(target, "python", timeout=1.0)
        assert [d.message for d in diags2] == ["pull-err"]
        assert requests == ["textDocument/diagnostic"]

        # Edit file -> didChange + didSave via _sync_document, then pull request returning unchanged
        target.write_text("x = 2\n", encoding="utf-8")
        diags3 = client.diagnostics(target, "python", timeout=1.0)
        assert notified == [
            "textDocument/didOpen",
            "textDocument/didChange",
            "textDocument/didSave",
        ]
        assert requests == ["textDocument/diagnostic", "textDocument/diagnostic"]
        assert [d.message for d in diags3] == ["pull-err"]
