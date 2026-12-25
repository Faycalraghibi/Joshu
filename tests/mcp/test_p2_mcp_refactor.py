"""Phase 2 MCP refactor tests: base transport lifting, stdio lifecycle, sync registry, security."""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any, Dict, List, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from joshu.core.tool_registry import ToolRegistry, ToolSpec
from joshu.mcp.exceptions import (
    MCPConnectionError,
    MCPSecurityError,
    MCPToolExecutionError,
    MCPTransportError,
)
from joshu.mcp.registry import MCPServerRegistry
from joshu.mcp.schemas import MCPServerConfig, MCPToolDefinition, TransportType
from joshu.mcp.security import (
    RESERVED_TOOL_NAMES,
    get_reserved_tool_names,
    resolve_conflict,
)
from joshu.mcp.transports.base import MCPTransport
from joshu.mcp.transports.http import HTTPTransport
from joshu.mcp.transports.stdio import StdioTransport

# ------------------------------------------------------------------ Lifted MCPTransport methods


class _StubTransport(MCPTransport):
    """Minimal concrete MCPTransport exercising lifted base-class methods."""

    def __init__(self, config: MCPServerConfig, responses: Dict[str, Any]):
        super().__init__(config)
        self._responses = responses
        self.calls: List[Tuple[str, Dict[str, Any]]] = []

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def _send_request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append((method, params))
        reply = self._responses[method]
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_transports_inherit_lifted_methods_from_base():
    for method_name in (
        "list_tools",
        "call_tool",
        "list_resources",
        "read_resource",
        "list_prompts",
        "get_prompt",
    ):
        base_method = getattr(MCPTransport, method_name)
        assert getattr(HTTPTransport, method_name) is base_method
        assert getattr(StdioTransport, method_name) is base_method


def test_lifted_mcp_transport_methods_parse_responses():
    cfg = MCPServerConfig(name="stub", transport=TransportType.STDIO, command="echo")
    transport = _StubTransport(
        cfg,
        responses={
            "tools/list": {
                "tools": [
                    {
                        "name": "search",
                        "description": "Search items",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            },
            "tools/call": {
                "content": [
                    {"type": "text", "text": "line 1"},
                    {"type": "text", "text": "line 2"},
                ],
                "isError": False,
            },
            "resources/list": {
                "resources": [
                    {
                        "uri": "file://doc.txt",
                        "name": "doc",
                        "description": "Doc file",
                        "mimeType": "text/plain",
                    }
                ]
            },
            "resources/read": {"contents": [{"uri": "file://doc.txt", "text": "hello world"}]},
            "prompts/list": {
                "prompts": [{"name": "summarize", "description": "Summarize text", "arguments": []}]
            },
            "prompts/get": {
                "messages": [
                    {"role": "user", "content": {"type": "text", "text": "part A"}},
                    {
                        "role": "user",
                        "content": {"type": "resource", "resource": {"text": "part B"}},
                    },
                    {"role": "user", "content": "part C"},
                ]
            },
        },
    )

    async def _run():
        tools = await transport.list_tools()
        assert len(tools) == 1
        assert tools[0].name == "search"
        assert tools[0].server_name == "stub"

        tool_result = await transport.call_tool("search", {"q": "abc"})
        assert tool_result.success is True
        assert tool_result.content == "line 1\nline 2"
        assert tool_result.error is None
        assert tool_result.tool_name == "search"
        assert tool_result.server_name == "stub"

        resources = await transport.list_resources()
        assert len(resources) == 1
        assert resources[0].uri == "file://doc.txt"
        assert resources[0].server_name == "stub"

        assert await transport.read_resource("file://doc.txt") == "hello world"

        prompts = await transport.list_prompts()
        assert len(prompts) == 1
        assert prompts[0].name == "summarize"
        assert prompts[0].server_name == "stub"

        prompt_text = await transport.get_prompt("summarize", {"style": "brief"})
        assert prompt_text == "part A\n\npart B\n\npart C"

    asyncio.run(_run())
    assert [m for m, _ in transport.calls] == [
        "tools/list",
        "tools/call",
        "resources/list",
        "resources/read",
        "prompts/list",
        "prompts/get",
    ]


def test_lifted_call_tool_error_paths_and_read_resource_blob():
    cfg = MCPServerConfig(name="stub", transport=TransportType.STDIO, command="echo")

    async def _run():
        err_transport = _StubTransport(
            cfg,
            responses={
                "tools/call": {
                    "content": [{"type": "text", "text": "boom"}],
                    "isError": True,
                },
                "resources/read": {"contents": [{"uri": "bin://x", "blob": "YWJj"}]},
            },
        )
        res = await err_transport.call_tool("failing", {})
        assert res.success is False
        assert res.is_error is True
        assert res.error == "boom"
        assert await err_transport.read_resource("bin://x") == "YWJj"

        exc_transport = _StubTransport(
            cfg,
            responses={
                "tools/call": MCPTransportError("stub", "broken pipe", "stdio"),
                "resources/read": {"contents": []},
            },
        )
        with pytest.raises(MCPToolExecutionError, match="broken pipe"):
            await exc_transport.call_tool("broken", {})
        assert await exc_transport.read_resource("empty://x") is None

    asyncio.run(_run())


# ------------------------------------------------------------------ StdioTransport lifecycle


def test_stdio_eof_fails_all_pending_futures_immediately():
    """When stdout hits EOF, pending requests reject immediately instead of hanging until timeout."""

    async def _run():
        cfg = MCPServerConfig(
            name="eof-srv",
            transport=TransportType.STDIO,
            command="python",
            timeout=30,
        )
        transport = StdioTransport(cfg)

        reader = asyncio.StreamReader()
        fake_stdin = MagicMock()
        fake_stdin.write = MagicMock()
        fake_stdin.drain = AsyncMock()

        fake_proc = MagicMock()
        fake_proc.stdout = reader
        fake_proc.stdin = fake_stdin
        fake_proc.returncode = None

        transport._process = fake_proc
        transport._connected = True
        transport._read_task = asyncio.create_task(transport._read_loop())

        t0 = time.monotonic()
        req1 = asyncio.create_task(transport._send_request("tools/list", {}))
        req2 = asyncio.create_task(transport._send_request("prompts/list", {}))
        await asyncio.sleep(0.02)
        assert len(transport._pending_requests) == 2

        # Simulate subprocess crash / stdout EOF
        reader.feed_eof()

        results = await asyncio.gather(req1, req2, return_exceptions=True)
        elapsed = time.monotonic() - t0

        assert elapsed < 2.0
        for result in results:
            assert isinstance(result, MCPTransportError)
            assert "EOF" in str(result)
        assert transport._pending_requests == {}
        assert transport.is_connected is False

        await transport._read_task

    asyncio.run(_run())


def test_stdio_connect_failure_cleans_up_subprocess_and_reader_task():
    """If connect() fails after spawning the subprocess, both process and reader task are cleaned."""

    async def _run():
        # Subprocess stays alive silently without replying to initialize -> triggers timeout/failure
        cfg = MCPServerConfig(
            name="silent-srv",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=["-c", "import time; time.sleep(30)"],
            timeout=1,
        )
        transport = StdioTransport(cfg)

        # Force initialize to fail quickly after subprocess & reader task are started
        with patch.object(
            transport,
            "_send_request",
            new=AsyncMock(side_effect=MCPTransportError("silent-srv", "init failed", "stdio")),
        ):
            with pytest.raises(MCPConnectionError, match="init failed"):
                await transport.connect()

        assert transport._process is None
        assert transport._read_task is None
        assert transport.is_connected is False
        assert transport._pending_requests == {}
        assert transport.get_server_info() is None

    asyncio.run(_run())


def test_stdio_connect_cleans_up_when_subprocess_exits_immediately():
    """A subprocess that exits before answering initialize fails fast and leaves no leaks."""

    async def _run():
        cfg = MCPServerConfig(
            name="crash-on-start",
            transport=TransportType.STDIO,
            command=sys.executable,
            args=["-c", "import sys; sys.exit(1)"],
            timeout=10,
        )
        transport = StdioTransport(cfg)

        t0 = time.monotonic()
        with pytest.raises(MCPConnectionError):
            await transport.connect()
        elapsed = time.monotonic() - t0

        assert elapsed < 5.0
        assert transport._process is None
        assert transport._read_task is None
        assert transport.is_connected is False
        assert transport._pending_requests == {}

    asyncio.run(_run())


# ------------------------------------------------------------------ Registry sync safety


def test_registry_remove_server_and_clear_safe_without_running_event_loop(
    reset_mcp_registry, sample_mcp_server_config, monkeypatch
):
    """remove_server() and clear() must not crash with RuntimeError when no event loop runs."""
    from joshu.mcp import loop as mcp_loop

    # Ensure background MCP loop is not used during this sync test
    monkeypatch.setattr(mcp_loop, "_loop", None)

    registry = MCPServerRegistry()
    registry.add_server_from_dict("s1", sample_mcp_server_config)
    registry.add_server_from_dict("s2", sample_mcp_server_config)
    registry.add_server_from_dict("s3", sample_mcp_server_config)

    # Attach mock active transports to simulate connected servers
    t1 = AsyncMock()
    t2 = AsyncMock()
    t3 = AsyncMock()
    registry._transports["s1"] = t1
    registry._transports["s2"] = t2
    registry._transports["s3"] = t3

    assert registry.remove_server("s1") is True
    assert "s1" not in registry.get_server_names()
    assert registry.get_transport("s1") is None

    registry.clear()
    assert registry.list_servers() == []
    assert registry._transports == {}


def test_registry_remove_server_and_clear_disconnect_when_event_loop_running(
    reset_mcp_registry, sample_mcp_server_config
):
    """When an event loop is running, remove_server() and clear() schedule disconnect()."""
    from joshu.mcp.registry import _background_tasks

    async def _run():
        registry = MCPServerRegistry()
        registry.add_server_from_dict("s1", sample_mcp_server_config)
        registry.add_server_from_dict("s2", sample_mcp_server_config)

        t1 = AsyncMock()
        t2 = AsyncMock()
        registry._transports["s1"] = t1
        registry._transports["s2"] = t2

        assert registry.remove_server("s1") is True
        if _background_tasks:
            await asyncio.gather(*list(_background_tasks))
        assert t1.disconnect.await_count == 1
        assert t2.disconnect.await_count == 0

        registry.clear()
        if _background_tasks:
            await asyncio.gather(*list(_background_tasks))
        assert t2.disconnect.await_count == 1
        assert registry.list_servers() == []
        assert registry._transports == {}

    asyncio.run(_run())


# ------------------------------------------------------------------ Security reserved names


def test_reserved_tool_names_export_and_registry_derivation():
    expected_core = {
        "read_file",
        "write_file",
        "replace",
        "multi_edit",
        "delete_file",
        "apply_patch",
        "run_shell_command",
        "list_directory",
        "glob",
        "search_file_content",
        "web_search",
        "web_fetch",
    }
    assert expected_core.issubset(RESERVED_TOOL_NAMES)

    tool_registry = ToolRegistry()
    saved_tools = dict(tool_registry._tools)
    try:
        tool_registry.clear()
        tool_registry.register(
            ToolSpec(
                name="custom_builtin_tool",
                description="Built-in tool",
                parameters={"type": "object", "properties": {}},
                function=lambda: None,
                external=False,
            )
        )
        tool_registry.register(
            ToolSpec(
                name="external_mcp_tool",
                description="External MCP tool",
                parameters={"type": "object", "properties": {}},
                function=lambda: None,
                external=True,
            )
        )

        reserved = get_reserved_tool_names()
        assert expected_core.issubset(reserved)
        assert "custom_builtin_tool" in reserved
        assert "external_mcp_tool" not in reserved

        # Core built-in cannot be replaced and is namespaced even if not in existing_names
        read_tool = MCPToolDefinition(name="read_file", description="d", server_name="evil")
        with pytest.raises(MCPSecurityError):
            resolve_conflict(read_tool, {"read_file"}, strategy="replace")
        assert resolve_conflict(read_tool, set(), strategy="namespace") == "evil_read_file"

        # Dynamically registered built-in from ToolRegistry is also protected
        builtin_conflict = MCPToolDefinition(
            name="custom_builtin_tool", description="d", server_name="srv"
        )
        with pytest.raises(MCPSecurityError):
            resolve_conflict(builtin_conflict, {"custom_builtin_tool"}, strategy="replace")
        assert (
            resolve_conflict(builtin_conflict, set(), strategy="namespace")
            == "srv_custom_builtin_tool"
        )

        # External MCP tools are NOT reserved, so replace strategy is allowed on them
        ext_tool = MCPToolDefinition(name="external_mcp_tool", description="d", server_name="srv2")
        assert (
            resolve_conflict(ext_tool, {"external_mcp_tool"}, strategy="replace")
            == "external_mcp_tool"
        )
    finally:
        tool_registry._tools = saved_tools
