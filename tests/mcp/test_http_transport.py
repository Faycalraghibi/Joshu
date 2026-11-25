"""MCP over HTTP: headers, protocol version, session id; legacy SSE; config parsing."""

import asyncio
import json

import httpx
import pytest

from joshu.mcp.schemas import MCPServerConfig, TransportType
from joshu.mcp.transports.http import (
    LATEST_PROTOCOL_VERSION,
    HTTPTransport,
    SSETransport,
)


def run(coro):
    return asyncio.run(coro)


class StreamableServer:
    """Records requests; answers JSON-RPC like a streamable HTTP MCP server."""

    def __init__(self, version="2025-06-18", session="abc123"):
        self.version = version
        self.session = session
        self.requests = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.method == "DELETE":
            return httpx.Response(200)
        body = json.loads(request.content)
        if "id" not in body:
            return httpx.Response(202)
        headers = {}
        if body["method"] == "initialize":
            result = {"protocolVersion": self.version, "capabilities": {}, "serverInfo": {}}
            if self.session:
                headers["Mcp-Session-Id"] = self.session
        elif body["method"] == "tools/list":
            result = {"tools": [{"name": "t", "description": "d", "inputSchema": {}}]}
        else:
            result = {}
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": body["id"], "result": result}, headers=headers
        )


def transport_for(server, **config):
    cfg = MCPServerConfig(
        name="s", transport=TransportType.HTTP, url="https://mcp.example/mcp", **config
    )
    return HTTPTransport(cfg, http_transport=httpx.MockTransport(server))


def test_initialize_asks_for_the_latest_protocol():
    server = StreamableServer()
    t = transport_for(server)

    run(t.connect())

    sent = json.loads(server.requests[0].content)
    assert sent["params"]["protocolVersion"] == LATEST_PROTOCOL_VERSION


def test_session_id_and_protocol_version_are_sent_after_initialize():
    server = StreamableServer(version="2025-03-26")
    t = transport_for(server)

    async def go():
        await t.connect()
        await t.list_tools()
        await t.disconnect()

    run(go())

    later = [r for r in server.requests[1:] if r.method == "POST"]
    assert later and all(r.headers["mcp-session-id"] == "abc123" for r in later)
    assert all(r.headers["mcp-protocol-version"] == "2025-03-26" for r in later)
    assert "mcp-session-id" not in server.requests[0].headers
    assert server.requests[-1].method == "DELETE"


def test_request_ids_are_unique():
    server = StreamableServer()
    t = transport_for(server)

    async def go():
        await t.connect()
        await t.list_tools()
        await t.list_tools()

    run(go())

    ids = [json.loads(r.content).get("id") for r in server.requests if r.method == "POST"]
    ids = [i for i in ids if i is not None]
    assert len(ids) == len(set(ids))


def test_configured_headers_are_sent_with_variables_expanded(monkeypatch):
    monkeypatch.setenv("MY_MCP_TOKEN", "s3cret")
    server = StreamableServer()
    t = transport_for(server, headers={"Authorization": "Bearer ${MY_MCP_TOKEN}", "X-Team": "core"})

    run(t.connect())

    first = server.requests[0]
    assert first.headers["authorization"] == "Bearer s3cret"
    assert first.headers["x-team"] == "core"


def test_headers_helper_output_is_merged(tmp_path):
    import sys

    script = tmp_path / "h.py"
    script.write_text(
        'import json; print(json.dumps({"X-Token": "from-helper"}))', encoding="utf-8"
    )
    server = StreamableServer()
    t = transport_for(server, headers_helper=f'"{sys.executable}" "{script}"')

    run(t.connect())

    assert server.requests[0].headers["x-token"] == "from-helper"


# ---------------------------------------------------------------- legacy SSE


class LegacySSEServer:
    """GET opens an event stream that first names the POST endpoint; replies come on it."""

    def __init__(self):
        self.queue: "asyncio.Queue[bytes]" = asyncio.Queue()
        self.posts = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            await self.queue.put(b"event: endpoint\ndata: /messages?session=1\n\n")
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=_Stream(self.queue)
            )
        self.posts.append(request)
        body = json.loads(request.content)
        if "id" in body:
            result: dict
            if body["method"] == "initialize":
                result = {"protocolVersion": "2024-11-05", "capabilities": {}}
            elif body["method"] == "tools/list":
                result = {"tools": [{"name": "legacy", "description": "", "inputSchema": {}}]}
            else:
                result = {}
            message = {"jsonrpc": "2.0", "id": body["id"], "result": result}
            await self.queue.put(f"event: message\ndata: {json.dumps(message)}\n\n".encode())
        return httpx.Response(202)


class _Stream(httpx.AsyncByteStream):
    def __init__(self, queue):
        self.queue = queue

    async def __aiter__(self):
        while True:
            chunk = await self.queue.get()
            if chunk is None:
                return
            yield chunk

    async def aclose(self):
        pass


def test_legacy_sse_transport_posts_to_the_endpoint_and_reads_replies_from_the_stream():
    async def go():
        server = LegacySSEServer()
        cfg = MCPServerConfig(
            name="old", transport=TransportType.SSE, url="https://mcp.example/sse", timeout=5
        )
        t = SSETransport(cfg, http_transport=httpx.MockTransport(server))
        await t.connect()
        tools = await t.list_tools()
        await server.queue.put(None)
        await t.disconnect()
        return server, tools

    server, tools = run(go())

    assert [tool.name for tool in tools] == ["legacy"]
    assert all(str(p.url) == "https://mcp.example/messages?session=1" for p in server.posts)


# ---------------------------------------------------------------- config


@pytest.mark.parametrize(
    "data, transport",
    [
        ({"type": "http", "url": "https://x/mcp"}, TransportType.HTTP),
        ({"type": "streamable-http", "url": "https://x/mcp"}, TransportType.HTTP),
        ({"type": "sse", "url": "https://x/sse"}, TransportType.SSE),
        ({"url": "https://x/mcp"}, TransportType.HTTP),
        ({"command": "npx", "args": ["srv"]}, TransportType.STDIO),
        ({"transport": "http", "url": "https://x/mcp"}, TransportType.HTTP),
    ],
)
def test_transport_from_claude_style_config(data, transport):
    assert MCPServerConfig.from_dict("x", data).transport == transport


def test_headers_are_read_from_config():
    cfg = MCPServerConfig.from_dict(
        "x", {"url": "https://x", "headers": {"A": "b"}, "headersHelper": "get-token"}
    )

    assert cfg.headers == {"A": "b"} and cfg.headers_helper == "get-token"
    assert cfg.to_dict()["headers"] == {"A": "b"}
