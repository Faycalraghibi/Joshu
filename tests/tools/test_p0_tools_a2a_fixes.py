"""Regression tests for Phase 0 fixes across tools, LSP, A2A, IDE, and MCP."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List

import pytest

from joshu.core.lsp import LSPClient, reset_lsp_manager
from joshu.core.tool_executor import ToolExecutor
from joshu.core.tool_registry import ToolRegistry
from joshu.ide.review import proposed_changes
from joshu.ide.server import IDEServer, ServerConfig
from joshu.tools import filesystem_tools, shell_tool

# ---------------------------------------------------------------------------
# 1. ToolExecutor._format_search_results / code_nav formatting
# ---------------------------------------------------------------------------


def test_tool_executor_formats_code_nav_results_without_crashing():
    executor = ToolExecutor(ToolRegistry())
    code_nav_payload = {
        "success": True,
        "action": "definition",
        "results": ["src/app.py:10:5: def greet():"],
    }
    formatted = executor.format_result_for_llm(
        {"success": True, "result": code_nav_payload, "error": None}
    )
    assert json.loads(formatted) == code_nav_payload


def test_tool_executor_formats_empty_code_nav_as_json():
    executor = ToolExecutor(ToolRegistry())
    code_nav_empty = {
        "success": True,
        "action": "references",
        "results": [],
        "message": "No results",
    }
    formatted = executor.format_result_for_llm(
        {"success": True, "result": code_nav_empty, "error": None}
    )
    assert json.loads(formatted) == code_nav_empty


def test_tool_executor_preserves_web_search_formatting():
    executor = ToolExecutor(ToolRegistry())
    web_results = {
        "success": True,
        "query": "joshu cli",
        "results": [
            {"title": "Joshu Docs", "url": "https://example.com", "snippet": "CLI assistant"}
        ],
        "error": None,
    }
    formatted = executor.format_result_for_llm(
        {"success": True, "result": web_results, "error": None}
    )
    assert "Search results for 'joshu cli':" in formatted
    assert "1. Joshu Docs" in formatted
    assert "URL: https://example.com" in formatted

    empty_web = {"success": True, "query": "no-matches", "results": [], "error": None}
    formatted_empty = executor.format_result_for_llm(
        {"success": True, "result": empty_web, "error": None}
    )
    assert formatted_empty == "No results found for query: no-matches"

    failed_web = {
        "success": False,
        "query": "broken",
        "results": [],
        "error": "timeout",
    }
    formatted_failed = executor.format_result_for_llm(
        {"success": True, "result": failed_web, "error": None}
    )
    assert formatted_failed == "Search failed: timeout"


# ---------------------------------------------------------------------------
# 2. /add-dir support in list_directory_tool and glob_tool
# ---------------------------------------------------------------------------


def test_list_directory_and_glob_in_extra_dir(tmp_path):
    workspace = tmp_path / "workspace"
    extra = tmp_path / "extra_dir"
    (workspace).mkdir()
    (extra / "pkg").mkdir(parents=True)
    (extra / "readme.txt").write_text("hi", encoding="utf-8")
    (extra / "pkg" / "mod.py").write_text("x = 1\n", encoding="utf-8")

    orig_root = filesystem_tools._workspace_root
    orig_extra = list(filesystem_tools._extra_dirs)
    try:
        filesystem_tools.set_workspace_root(workspace)
        filesystem_tools._extra_dirs.clear()
        filesystem_tools.add_workspace_dir(extra)

        listed = filesystem_tools.list_directory_tool(str(extra), respect_gitignore=False)
        assert listed["success"] is True
        entry_paths = {e["path"] for e in listed["entries"]}
        assert "readme.txt" in entry_paths
        assert "pkg" in entry_paths

        listed_sub = filesystem_tools.list_directory_tool(
            str(extra / "pkg"), respect_gitignore=False
        )
        assert listed_sub["success"] is True
        assert [Path(e["path"]).as_posix() for e in listed_sub["entries"]] == ["pkg/mod.py"]

        globbed = filesystem_tools.glob_tool("**/*.py", path=str(extra), respect_gitignore=False)
        assert globbed["success"] is True
        assert [Path(m["path"]).as_posix() for m in globbed["matches"]] == ["pkg/mod.py"]
    finally:
        filesystem_tools._workspace_root = orig_root
        filesystem_tools._extra_dirs[:] = orig_extra


# ---------------------------------------------------------------------------
# 3. shell_tool: detached log handle cleanup & background process locking
# ---------------------------------------------------------------------------


def test_detached_process_closes_log_handle_after_completion(tmp_path):
    script = tmp_path / "short_ticker.py"
    script.write_text(
        "import time\n"
        "print('first', flush=True)\n"
        "time.sleep(0.4)\n"
        "print('second', flush=True)\n"
        "time.sleep(0.4)\n"
        "print('done', flush=True)\n",
        encoding="utf-8",
    )

    captured_sink: List[Any] = []
    orig_detach = shell_tool._detach

    def spy_detach(process, command, lock, buffers, sink, *args, **kwargs):
        result = orig_detach(process, command, lock, buffers, sink, *args, **kwargs)
        with lock:
            if sink:
                captured_sink.append(sink[0])
        return result

    shell_tool.set_detachable(True)
    shell_tool._detach = spy_detach  # type: ignore[assignment]
    process_id = None
    try:

        def trigger_detach():
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not shell_tool.foreground_running():
                time.sleep(0.02)
            time.sleep(0.25)
            shell_tool.request_detach()

        t = threading.Thread(target=trigger_detach, daemon=True)
        t.start()
        res = shell_tool.run_shell_command_tool(f'"{sys.executable}" "{script}"', timeout=30)
        t.join(timeout=5)
        assert res.get("backgrounded") is True
        process_id = res["process_id"]

        # Wait for the detached command to finish naturally
        status = shell_tool.bash_output_tool(process_id, timeout=10)
        assert status["status"] == "completed"
        assert "done" in status["output"]

        # Give reader threads a moment to close the sink after EOF
        deadline = time.monotonic() + 5
        while captured_sink and not captured_sink[0].closed and time.monotonic() < deadline:
            time.sleep(0.05)

        if captured_sink:
            assert captured_sink[0].closed is True
    finally:
        shell_tool._detach = orig_detach  # type: ignore[assignment]
        shell_tool.set_detachable(False)
        if process_id:
            shell_tool.stop_background_process(process_id)


# ---------------------------------------------------------------------------
# 4. A2A /executeCommand error_message & confirmation response event type
# ---------------------------------------------------------------------------


def test_a2a_execute_command_streams_error_message(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from joshu.a2a.commands.registry import get_command_registry
    from joshu.a2a.commands.types import BaseCommand, CommandContext, CommandResult
    from joshu.a2a.server import app

    class FailingCommand(BaseCommand):
        def __init__(self) -> None:
            super().__init__(_name="p0_failing_cmd", _description="Test failing command")

        async def execute(
            self, ctx: CommandContext, args: Dict[str, Any]
        ) -> AsyncIterator[CommandResult]:
            yield CommandResult.make_error("boom-error-detail", message="command failed")

    registry = get_command_registry()
    cmd = FailingCommand()
    registry.register(cmd)
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "p0-token")
    try:
        client = TestClient(app)
        resp = client.post(
            "/executeCommand",
            json={"command": "p0_failing_cmd", "args": {}},
            headers={"Authorization": "Bearer p0-token"},
        )
        assert resp.status_code == 200
        assert "boom-error-detail" in resp.text
        assert "AttributeError" not in resp.text
        assert "event: complete" in resp.text
    finally:
        registry.unregister("p0_failing_cmd")


def test_a2a_respond_to_confirmation_emits_confirmation_response():
    from joshu.a2a.event_bus import ExecutionEventBus
    from joshu.a2a.events import ConfirmationOption, EventType
    from joshu.a2a.executor import AgentExecutor
    from joshu.a2a.task import AgentSettings
    from joshu.a2a.task_store import InMemoryTaskStore

    async def run():
        bus = ExecutionEventBus()
        executor = AgentExecutor(task_store=InMemoryTaskStore(), event_bus=bus)
        task = await executor.create_task("run tool", AgentSettings())
        task.start()
        task.request_input("call-42")

        received = []

        async def collect():
            async for event in bus.subscribe(task.task_id):
                received.append(event)
                if event.event_type == EventType.CONFIRMATION_RESPONSE:
                    break

        subscriber = asyncio.create_task(collect())
        await asyncio.sleep(0.05)

        ok = await executor.respond_to_confirmation(
            task.task_id, "call-42", ConfirmationOption.PROCEED_ONCE.value
        )
        assert ok is True
        await asyncio.wait_for(subscriber, timeout=5)
        return received

    events = asyncio.run(run())
    conf_events = [e for e in events if e.event_type == EventType.CONFIRMATION_RESPONSE]
    assert len(conf_events) == 1
    assert conf_events[0].data == {"call_id": "call-42", "response": "proceed_once"}


# ---------------------------------------------------------------------------
# 5. IDE CRLF review & IDEServer lock
# ---------------------------------------------------------------------------


def test_ide_review_proposed_changes_handles_crlf_files(tmp_path):
    orig_root = filesystem_tools._workspace_root
    try:
        filesystem_tools.set_workspace_root(tmp_path)
        target = tmp_path / "win.py"
        target.write_bytes(b"line1\r\nline2\r\nline3\r\n")

        changes = proposed_changes(
            "replace",
            {
                "path": "win.py",
                "old_string": "line1\nline2",
                "new_string": "line1\nLINE2",
            },
        )
        assert len(changes) == 1
        _path, old, new = changes[0]
        assert old == "line1\nline2\nline3\n"
        assert new == "line1\nLINE2\nline3\n"

        target.write_bytes(b"foo\r\nbar\r\nfoo\r\n")
        changes_all = proposed_changes(
            "replace",
            {
                "path": "win.py",
                "old_string": "foo\n",
                "new_string": "FOO\n",
                "all_occurrences": True,
            },
        )
        assert len(changes_all) == 1
        assert changes_all[0][2] == "FOO\nbar\nFOO\n"
    finally:
        filesystem_tools._workspace_root = orig_root


def test_ide_server_concurrent_proposals_and_context_updates():
    server = IDEServer(ServerConfig())
    errors: List[Exception] = []

    def worker(idx: int) -> None:
        try:
            for j in range(25):
                proposal = server.propose(f"/f{idx}_{j}.py", "a", "b")
                server._update_context({"active_file": f"/f{idx}_{j}.py"})
                if j % 2 == 0:
                    server._accept_diff(proposal.proposal_id)
                else:
                    server._reject_diff(proposal.proposal_id)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert errors == []


# ---------------------------------------------------------------------------
# 6. LSPClient._send lock & reset_lsp_manager lock
# ---------------------------------------------------------------------------


def test_lsp_client_send_serializes_concurrent_writes(tmp_path):
    class SerialCheckStdin:
        def __init__(self) -> None:
            self._active = 0
            self.overlapped = False
            self.frames: List[bytes] = []

        def write(self, data: bytes) -> int:
            self._active += 1
            if self._active > 1:
                self.overlapped = True
            time.sleep(0.005)
            self.frames.append(data)
            return len(data)

        def flush(self) -> None:
            if self._active > 1:
                self.overlapped = True
            self._active -= 1

    class FakeProc:
        def __init__(self) -> None:
            self.stdin = SerialCheckStdin()

        def poll(self) -> None:
            return None

    client = LSPClient(["fake-lsp"], tmp_path, "python")
    client._process = FakeProc()  # type: ignore[assignment]
    client._alive = True

    errors: List[Exception] = []

    def sender(idx: int) -> None:
        try:
            for n in range(10):
                client._send({"jsonrpc": "2.0", "id": idx * 100 + n, "method": "ping"})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=sender, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert errors == []
    assert client._process.stdin.overlapped is False
    assert len(client._process.stdin.frames) == 40


def test_reset_lsp_manager_acquires_manager_lock():
    from joshu.core import lsp

    acquired_while_locked = threading.Event()
    finished = threading.Event()

    def call_reset() -> None:
        reset_lsp_manager()
        finished.set()

    with lsp._manager_lock:
        t = threading.Thread(target=call_reset, daemon=True)
        t.start()
        time.sleep(0.1)
        if finished.is_set():
            acquired_while_locked.set()

    t.join(timeout=5)
    assert not acquired_while_locked.is_set()
    assert finished.is_set()
