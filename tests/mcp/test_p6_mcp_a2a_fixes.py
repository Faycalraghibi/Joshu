"""Phase 6 regression tests for MCP stdio secret isolation, SSE OAuth 401 refresh,
A2A JSON-RPC run eviction & event bounding, and GitService."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from joshu.a2a import jsonrpc
from joshu.a2a.event_bus import ExecutionEventBus
from joshu.a2a.events import AgentExecutionEvent
from joshu.a2a.executor import AgentExecutor
from joshu.a2a.task import TaskState
from joshu.a2a.task_store import InMemoryTaskStore
from joshu.commands.handlers import GitService, RestoreToolCallData, perform_restore
from joshu.commands.types import ErrorActionReturn, MessageActionReturn
from joshu.core import secrets
from joshu.mcp import oauth
from joshu.mcp.exceptions import MCPConnectionError
from joshu.mcp.schemas import MCPServerConfig, TransportType
from joshu.mcp.transports.http import SSETransport
from joshu.mcp.transports.stdio import StdioTransport

# ------------------------------------------------------------------ 1. Stdio secret stripping


def test_stdio_transport_strips_ambient_secrets_and_preserves_explicit_env(monkeypatch, tmp_path):
    """Stdio MCP servers inherit child_environment() (secrets stripped) + explicit config.env."""
    monkeypatch.setattr(secrets, "_loaded_variables", set())

    before = dict(os.environ)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-secret-should-be-stripped")
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "a2a-secret-should-be-stripped")
    secrets.note_loaded_variables(before)

    server_script = tmp_path / "env_echo_mcp.py"
    server_script.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if 'id' in msg and msg.get('method') == 'initialize':",
                "        reply = {",
                "            'jsonrpc': '2.0',",
                "            'id': msg['id'],",
                "            'result': {",
                "                'protocolVersion': '2024-11-05',",
                "                'capabilities': {},",
                "                'env': {",
                "                    'OPENAI_API_KEY': os.environ.get('OPENAI_API_KEY'),",
                "                    'JOSHU_A2A_TOKEN': os.environ.get('JOSHU_A2A_TOKEN'),",
                "                    'EXPLICIT_MCP_VAR': os.environ.get('EXPLICIT_MCP_VAR'),",
                "                },",
                "            },",
                "        }",
                "        sys.stdout.write(json.dumps(reply) + '\\n')",
                "        sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )

    async def _run():
        cfg = MCPServerConfig(
            name="env-check",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=[str(server_script)],
            env={"EXPLICIT_MCP_VAR": "kept-value"},
            timeout=10,
        )
        transport = StdioTransport(cfg)
        try:
            assert await transport.connect() is True
            return transport.get_server_info()
        finally:
            await transport.disconnect()

    info = asyncio.run(_run())
    assert info is not None
    child_env = info["env"]
    assert child_env["OPENAI_API_KEY"] is None
    assert child_env["JOSHU_A2A_TOKEN"] is None
    assert child_env["EXPLICIT_MCP_VAR"] == "kept-value"


def test_stdio_transport_allows_explicit_secret_override_in_config_env(monkeypatch, tmp_path):
    """Explicitly configured keys in config.env still override child_environment()."""
    monkeypatch.setattr(secrets, "_loaded_variables", set())

    before = dict(os.environ)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-ambient-secret-should-be-stripped")
    secrets.note_loaded_variables(before)

    server_script = tmp_path / "env_override_mcp.py"
    server_script.write_text(
        "\n".join(
            [
                "import json, os, sys",
                "for line in sys.stdin:",
                "    msg = json.loads(line)",
                "    if 'id' in msg and msg.get('method') == 'initialize':",
                "        reply = {",
                "            'jsonrpc': '2.0',",
                "            'id': msg['id'],",
                "            'result': {",
                "                'protocolVersion': '2024-11-05',",
                "                'capabilities': {},",
                "                'key': os.environ.get('OPENAI_API_KEY'),",
                "            },",
                "        }",
                "        sys.stdout.write(json.dumps(reply) + '\\n')",
                "        sys.stdout.flush()",
            ]
        ),
        encoding="utf-8",
    )

    async def _run():
        cfg = MCPServerConfig(
            name="env-override",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=[str(server_script)],
            env={"OPENAI_API_KEY": "sk-explicit-for-this-server"},
            timeout=10,
        )
        transport = StdioTransport(cfg)
        try:
            assert await transport.connect() is True
            return transport.get_server_info()
        finally:
            await transport.disconnect()

    info = asyncio.run(_run())
    assert info is not None
    assert info["key"] == "sk-explicit-for-this-server"


# ------------------------------------------------------------------ 2. SSETransport 401 OAuth


class _QueueStream(httpx.AsyncByteStream):
    def __init__(self, queue: "asyncio.Queue[bytes | None]") -> None:
        self.queue = queue

    async def __aiter__(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self) -> None:
        pass


class _OAuthSSEServer:
    """Legacy SSE MCP server that enforces Bearer token auth on GET and/or POST."""

    def __init__(self, valid_get_token: str, valid_post_token: str) -> None:
        self.valid_get_token = valid_get_token
        self.valid_post_token = valid_post_token
        self.queue: "asyncio.Queue[bytes | None]" = asyncio.Queue()
        self.get_auth_headers: List[str | None] = []
        self.post_auth_headers: List[str | None] = []
        self.post_urls: List[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization")
        if request.method == "GET":
            self.get_auth_headers.append(auth)
            if auth != f"Bearer {self.valid_get_token}":
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": 'Bearer resource_metadata="https://sse.example/m"'
                    },
                )
            await self.queue.put(b"event: endpoint\ndata: /messages?session=42\n\n")
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_QueueStream(self.queue),
            )

        self.post_auth_headers.append(auth)
        self.post_urls.append(str(request.url))
        if auth != f"Bearer {self.valid_post_token}":
            return httpx.Response(
                401,
                headers={"WWW-Authenticate": 'Bearer realm="mcp-post"'},
            )
        body = json.loads(request.content)
        if "id" in body:
            result: Dict[str, Any]
            if body["method"] == "initialize":
                result = {"protocolVersion": "2024-11-05", "capabilities": {}}
            elif body["method"] == "tools/list":
                result = {"tools": [{"name": "sse_tool", "description": "d", "inputSchema": {}}]}
            else:
                result = {}
            msg = {"jsonrpc": "2.0", "id": body["id"], "result": result}
            await self.queue.put(f"event: message\ndata: {json.dumps(msg)}\n\n".encode())
        return httpx.Response(202)


def test_sse_transport_refreshes_oauth_token_on_get_401(monkeypatch):
    """SSETransport refreshes OAuth once when initial GET returns 401 and reconnects."""
    url = "https://sse.example/sse"
    oauth.save_auth("sse-get", {"access_token": "expired-token", "server_url": url})
    refresh_calls: List[str] = []

    def fake_refresh(name: str) -> str:
        refresh_calls.append(name)
        return "fresh-token"

    monkeypatch.setattr(oauth, "refresh", fake_refresh)

    async def _run():
        server = _OAuthSSEServer(valid_get_token="fresh-token", valid_post_token="fresh-token")
        cfg = MCPServerConfig(name="sse-get", transport=TransportType.SSE, url=url, timeout=5)
        transport = SSETransport(cfg, http_transport=httpx.MockTransport(server))
        try:
            assert await transport.connect() is True
            tools = await transport.list_tools()
            return server, transport, tools
        finally:
            await server.queue.put(None)
            await transport.disconnect()

    server, transport, tools = asyncio.run(_run())
    assert refresh_calls == ["sse-get"]
    assert server.get_auth_headers == ["Bearer expired-token", "Bearer fresh-token"]
    assert transport.auth_challenge.startswith("Bearer")
    assert [tool.name for tool in tools] == ["sse_tool"]


def test_sse_transport_get_401_without_refresh_surfaces_login_error_without_fallback(monkeypatch):
    """A 401 on GET without refresh must raise MCPConnectionError, not fall back to HTTP POST."""
    url = "https://sse.example/sse"
    monkeypatch.setattr(oauth, "refresh", lambda name: None)
    post_called = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_called
        if request.method == "GET":
            return httpx.Response(
                401,
                headers={"WWW-Authenticate": 'Bearer resource_metadata="https://sse.example/prm"'},
            )
        post_called = True
        return httpx.Response(404)

    cfg = MCPServerConfig(name="sse-unauth", transport=TransportType.SSE, url=url, timeout=5)
    transport = SSETransport(cfg, http_transport=httpx.MockTransport(handler))

    with pytest.raises(MCPConnectionError, match="joshu mcp login sse-unauth"):
        asyncio.run(transport.connect())

    assert post_called is False
    assert transport.auth_challenge == 'Bearer resource_metadata="https://sse.example/prm"'


def test_sse_transport_405_still_falls_back_to_streamable_http():
    """Genuine non-401 GET rejection (e.g. 405) still falls back to streamable HTTP."""
    url = "https://streamable.example/mcp"
    methods: List[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(405)
        body = json.loads(request.content)
        if "id" not in body:
            return httpx.Response(202)
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {"protocolVersion": "2025-06-18", "capabilities": {}},
            },
        )

    async def _run():
        cfg = MCPServerConfig(name="fallback", transport=TransportType.SSE, url=url, timeout=5)
        transport = SSETransport(cfg, http_transport=httpx.MockTransport(handler))
        try:
            assert await transport.connect() is True
        finally:
            await transport.disconnect()

    asyncio.run(_run())
    assert methods[0] == "GET"
    assert "POST" in methods


def test_sse_transport_refreshes_oauth_token_on_post_401(monkeypatch):
    """SSETransport refreshes OAuth and retries POST to _endpoint once on 401."""
    url = "https://sse.example/sse"
    oauth.save_auth("sse-post", {"access_token": "initial-token", "server_url": url})
    refresh_calls: List[str] = []

    def fake_refresh(name: str) -> str:
        refresh_calls.append(name)
        return "rotated-token"

    monkeypatch.setattr(oauth, "refresh", fake_refresh)

    async def _run():
        server = _OAuthSSEServer(valid_get_token="initial-token", valid_post_token="initial-token")
        cfg = MCPServerConfig(name="sse-post", transport=TransportType.SSE, url=url, timeout=5)
        transport = SSETransport(cfg, http_transport=httpx.MockTransport(server))
        try:
            assert await transport.connect() is True
            # Rotate token requirement mid-session so the next POST returns 401
            server.valid_post_token = "rotated-token"
            tools = await transport.list_tools()
            return server, transport, tools
        finally:
            await server.queue.put(None)
            await transport.disconnect()

    server, transport, tools = asyncio.run(_run())
    assert refresh_calls == ["sse-post"]
    assert [tool.name for tool in tools] == ["sse_tool"]
    assert server.post_auth_headers[-2:] == ["Bearer initial-token", "Bearer rotated-token"]
    assert all(u == "https://sse.example/messages?session=42" for u in server.post_urls)
    assert transport.auth_challenge == 'Bearer realm="mcp-post"'


# ------------------------------------------------------------------ 3. A2A JsonRpcHandler & Run


def test_jsonrpc_keep_evicts_completed_runs_past_pinned_input_required_run(monkeypatch):
    """A pinned unfinished run at the front of handler.runs must not block evicting done runs."""
    monkeypatch.setattr(jsonrpc, "MAX_RUNS", 4)
    executor = AgentExecutor(task_store=InMemoryTaskStore(), event_bus=ExecutionEventBus())
    handler = jsonrpc.JsonRpcHandler()

    pinned = jsonrpc.Run(executor, "pinned-input-required", "ctx")
    pinned.state = TaskState.INPUT_REQUIRED.value
    pinned.done = False
    handler._keep(pinned)

    for idx in range(10):
        completed = jsonrpc.Run(executor, f"done-{idx}", "ctx")
        completed.state = TaskState.COMPLETED.value
        completed.done = True
        handler._keep(completed)

    assert "pinned-input-required" in handler.runs
    assert len(handler.runs) == 4
    # Oldest completed runs evicted, newest 3 completed runs retained alongside pinned run
    assert list(handler.runs.keys()) == [
        "pinned-input-required",
        "done-7",
        "done-8",
        "done-9",
    ]


def test_jsonrpc_run_events_are_bounded_and_pruned_after_completion(monkeypatch):
    """Run.events is capped at MAX_RUN_EVENTS while active and cleared when done with no readers."""
    monkeypatch.setattr(jsonrpc, "MAX_RUN_EVENTS", 25)
    executor = AgentExecutor(task_store=InMemoryTaskStore(), event_bus=ExecutionEventBus())
    run = jsonrpc.Run(executor, "bounded-run", "ctx")

    for seq in range(60):
        run._record(AgentExecutionEvent.message("bounded-run", f"msg-{seq}", sequence=seq))

    assert len(run.events) == 25
    assert run.event_offset == 35
    assert run.event_count == 60
    assert run.events[0].data["content"] == "msg-35"
    assert run.events[-1].data["content"] == "msg-59"

    # Active subscriber prevents premature pruning on completion
    run.add_subscriber()
    run.done = True
    run._prune_events()
    assert len(run.events) == 25

    # Once subscriber leaves, retained events are freed while event_count stays monotonic
    run.remove_subscriber()
    assert run.events == []
    assert run.event_count == 60


# ------------------------------------------------------------------ 4. GitService


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return proc.stdout.strip()


def test_git_service_real_repo_operations_and_safety(tmp_path: Path):
    """GitService runs real git commands safely and rejects option-like or invalid refs."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")

    sample = repo / "hello.txt"
    sample.write_text("v1\n", encoding="utf-8")
    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "initial")

    svc = GitService(project_root=repo)
    commit1 = svc.get_current_commit()
    assert commit1 is not None and len(commit1) >= 40
    assert svc.has_uncommitted_changes() is False

    # Dirty working tree detection
    sample.write_text("v2\n", encoding="utf-8")
    assert svc.has_uncommitted_changes() is True

    _git(repo, "add", "hello.txt")
    _git(repo, "commit", "-m", "second")
    commit2 = svc.get_current_commit()
    assert commit2 is not None and commit2 != commit1
    assert svc.has_uncommitted_changes() is False

    # Option-like / invalid commit hashes are safely rejected
    assert svc.checkout_commit("--help") is False
    assert svc.checkout_commit("-b evil") is False
    assert svc.checkout_commit("") is False
    assert svc.checkout_commit("deadbeefdeadbeef") is False

    # Checkout commit1 restores file contents and updates HEAD
    assert svc.checkout_commit(commit1) is True
    assert svc.get_current_commit() == commit1
    assert sample.read_text(encoding="utf-8") == "v1\n"

    # perform_restore integrates with GitService for both valid and invalid commits
    ok_actions = list(
        perform_restore(
            RestoreToolCallData(
                checkpoint_tag="cp-ok", history=[], client_history=[], commit_hash=commit2
            ),
            svc,
        )
    )
    assert not any(isinstance(a, ErrorActionReturn) for a in ok_actions)
    assert any(
        isinstance(a, MessageActionReturn) and a.message_type == "success" for a in ok_actions
    )
    assert sample.read_text(encoding="utf-8") == "v2\n"

    bad_actions = list(
        perform_restore(
            RestoreToolCallData(
                checkpoint_tag="cp-bad", history=[], client_history=[], commit_hash="not-a-commit"
            ),
            svc,
        )
    )
    assert any(
        isinstance(a, ErrorActionReturn) and a.error_code == "GIT_CHECKOUT_FAILED"
        for a in bad_actions
    )


def test_git_service_non_git_directory_returns_safe_defaults(tmp_path: Path):
    """GitService degrades cleanly outside a git repository."""
    non_git = tmp_path / "non_git"
    non_git.mkdir()
    svc = GitService(project_root=non_git)
    assert svc.get_current_commit() is None
    assert svc.has_uncommitted_changes() is False
    assert svc.checkout_commit("HEAD") is False

    missing = tmp_path / "does-not-exist"
    missing_svc = GitService(project_root=missing)
    assert missing_svc.get_current_commit() is None
    assert missing_svc.has_uncommitted_changes() is False
    assert missing_svc.checkout_commit("HEAD") is False
