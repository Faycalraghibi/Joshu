"""
MCP HTTP transports.

HTTPTransport is the streamable HTTP transport: every JSON-RPC message is a
POST, answered with JSON or an event stream. The session id the server gives
at initialize (Mcp-Session-Id) and the negotiated protocol version
(MCP-Protocol-Version) are sent with every later request.

SSETransport is the older HTTP+SSE transport (`type: sse`): a GET opens an
event stream whose first `endpoint` event names the URL to POST to, and
replies arrive on the stream. When the server doesn't answer that way it
falls back to streamable HTTP.

Both send the configured `headers` (${VAR} expanded) plus whatever JSON
object the `headers_helper` command prints, and the OAuth token saved by
`joshu mcp login` unless an Authorization header is configured (see
joshu.mcp.oauth). A 401 refreshes the token once; without one, the error
says to log in.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import re
import subprocess
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin

import httpx

from joshu import __version__
from joshu.mcp.exceptions import (
    MCPConnectionError,
    MCPTimeoutError,
    MCPToolExecutionError,
    MCPTransportError,
)
from joshu.mcp.schemas import (
    MCPContentBlock,
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerConfig,
    MCPToolDefinition,
    MCPToolResult,
)
from joshu.mcp.transports.base import MCPTransport

logger = logging.getLogger(__name__)

LATEST_PROTOCOL_VERSION = "2025-06-18"
HELPER_TIMEOUT = 15


def expand_variables(value: str) -> str:
    """${VAR} replaced by the environment variable (empty when unset)."""
    return re.sub(
        r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", lambda m: os.environ.get(m.group(1), ""), value
    )


def resolve_headers(config: MCPServerConfig) -> Dict[str, str]:
    """The configured headers plus the headers helper's output."""
    headers = {k: expand_variables(v) for k, v in (config.headers or {}).items()}
    if config.headers_helper:
        try:
            done = subprocess.run(
                config.headers_helper,
                shell=True,
                capture_output=True,
                text=True,
                timeout=HELPER_TIMEOUT,
            )
            extra = json.loads(done.stdout or "{}")
            if done.returncode != 0 or not isinstance(extra, dict):
                raise ValueError(f"exit code {done.returncode}: {done.stderr.strip()[:200]}")
            headers.update({str(k): str(v) for k, v in extra.items()})
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            raise MCPConnectionError(config.name, f"headers_helper failed: {e}")
    return headers


class HTTPTransport(MCPTransport):
    """
    HTTP transport for MCP servers.

    Communicates with MCP servers over HTTP using streamable responses.
    Supports both standard HTTP and Server-Sent Events (SSE) for streaming.
    """

    def __init__(
        self,
        config: MCPServerConfig,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        """
        Initialize the HTTP transport.

        Args:
            config: Server configuration with url.
            http_transport: httpx transport to use (tests)
        """
        super().__init__(config)
        self._client: Optional[httpx.AsyncClient] = None
        self._session_id: Optional[str] = None
        self._protocol_version: Optional[str] = None
        self._http_transport = http_transport
        self._ids = itertools.count(1)
        # The WWW-Authenticate header of the last 401 (for `joshu mcp login`)
        self.auth_challenge = ""

    def _uses_oauth(self, headers: Dict[str, str]) -> bool:
        return not any(k.lower() == "authorization" for k in headers)

    def _new_client(self, accept: str) -> httpx.AsyncClient:
        from joshu.mcp import oauth

        headers = {"Content-Type": "application/json", "Accept": accept}
        headers.update(resolve_headers(self.config))
        if self._uses_oauth(headers) and self.config.url:
            token = oauth.access_token(self.server_name, self.config.url)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return httpx.AsyncClient(
            timeout=httpx.Timeout(self.config.timeout),
            headers=headers,
            transport=self._http_transport,
        )

    def _session_headers(self) -> Dict[str, str]:
        headers = {}
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._protocol_version:
            headers["MCP-Protocol-Version"] = self._protocol_version
        return headers

    def _initialize_params(self) -> Dict[str, Any]:
        return {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "joshu", "version": __version__},
        }

    async def connect(self) -> bool:
        """
        Initialize HTTP client and handshake with server.

        Returns:
            True if connection successful.

        Raises:
            MCPConnectionError: If connection fails.
        """
        if self._connected:
            return True

        if not self.config.url:
            raise MCPConnectionError(self.server_name, "No URL specified for HTTP transport")

        try:
            self._client = self._new_client("application/json, text/event-stream")
            await self._initialize()

            # Send initialized notification
            await self._send_notification("notifications/initialized", {})

            logger.info(f"Connected to MCP server: {self.server_name} at {self.config.url}")
            return True

        except Exception as e:
            logger.error(f"Failed to connect to MCP server {self.server_name}: {e}")
            if self._client:
                await self._client.aclose()
                self._client = None
            if isinstance(e, MCPConnectionError):
                raise
            raise MCPConnectionError(self.server_name, str(e))

    async def _initialize(self) -> None:
        """The initialize handshake; keeps the server's protocol version."""
        result = await self._send_request("initialize", self._initialize_params())
        self._server_info = result
        self._protocol_version = str(result.get("protocolVersion") or LATEST_PROTOCOL_VERSION)
        self._connected = True

    async def disconnect(self) -> None:
        """End the session (DELETE, when the server gave one) and close the client."""
        if self._client:
            if self._session_id and self.config.url:
                try:
                    await self._client.delete(self.config.url, headers=self._session_headers())
                except Exception as e:
                    logger.debug(f"Ending the session with {self.server_name} failed: {e}")
            try:
                await self._client.aclose()
            except Exception as e:
                logger.warning(f"Error closing HTTP client for {self.server_name}: {e}")
            self._client = None

        self._connected = False
        self._session_id = None
        self._protocol_version = None
        logger.info(f"Disconnected from MCP server: {self.server_name}")

    async def list_tools(self) -> List[MCPToolDefinition]:
        """Get list of available tools."""
        result = await self._send_request("tools/list", {})
        tools = []

        for tool_data in result.get("tools", []):
            tool = MCPToolDefinition.from_mcp_response(tool_data, self.server_name)
            tools.append(tool)

        logger.debug(f"Server {self.server_name} has {len(tools)} tools")
        return tools

    async def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> MCPToolResult:
        """Execute a tool on the server."""
        try:
            result = await self._send_request(
                "tools/call",
                {
                    "name": name,
                    "arguments": arguments,
                },
            )

            # Parse content blocks
            content_blocks = []
            for block in result.get("content", []):
                content_blocks.append(MCPContentBlock.from_mcp_response(block))

            # Extract text content
            text_content = "\n".join(block.get_text_content() for block in content_blocks)

            is_error = result.get("isError", False)

            return MCPToolResult(
                success=not is_error,
                content=text_content if text_content else result.get("content"),
                error=text_content if is_error else None,
                tool_name=name,
                server_name=self.server_name,
                is_error=is_error,
            )

        except Exception as e:
            logger.error(f"Tool execution failed: {name} on {self.server_name}: {e}")
            raise MCPToolExecutionError(name, str(e), self.server_name)

    async def list_resources(self) -> List[MCPResourceDefinition]:
        """Get list of available resources."""
        result = await self._send_request("resources/list", {})
        resources = []

        for resource_data in result.get("resources", []):
            resource = MCPResourceDefinition.from_mcp_response(resource_data, self.server_name)
            resources.append(resource)

        return resources

    async def read_resource(self, uri: str) -> Any:
        """Read a resource from the server."""
        result = await self._send_request("resources/read", {"uri": uri})

        contents = result.get("contents", [])
        if contents:
            first = contents[0]
            if first.get("text"):
                return first["text"]
            elif first.get("blob"):
                return first["blob"]

        return None

    async def list_prompts(self) -> List[MCPPromptDefinition]:
        """Get list of available prompts."""
        result = await self._send_request("prompts/list", {})
        prompts = []

        for prompt_data in result.get("prompts", []):
            prompt = MCPPromptDefinition.from_mcp_response(prompt_data, self.server_name)
            prompts.append(prompt)

        return prompts

    async def _send_request(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Send a JSON-RPC request over HTTP.

        Args:
            method: RPC method name.
            params: Method parameters.

        Returns:
            Response result.

        Raises:
            MCPTransportError: If request fails.
            MCPTimeoutError: If request times out.
        """
        if not self._client:
            raise MCPTransportError(self.server_name, "Not connected", "http")

        request = {
            "jsonrpc": "2.0",
            "id": next(self._ids),
            "method": method,
            "params": params,
        }

        try:
            response = await self._client.post(
                self.config.url,
                json=request,
                headers=self._session_headers(),
            )
            if response.status_code == 401:
                response = await self._after_unauthorized(response, request)
            response.raise_for_status()
            session = response.headers.get("mcp-session-id")
            if session and method == "initialize":
                self._session_id = session

            # Check content type for SSE
            content_type = response.headers.get("content-type", "")

            if "text/event-stream" in content_type:
                # Handle SSE response
                return await self._handle_sse_response(response)
            else:
                # Standard JSON response
                data = response.json()

                if "error" in data:
                    error = data["error"]
                    raise MCPTransportError(
                        self.server_name, error.get("message", "Unknown error"), "http"
                    )

                return data.get("result", {})

        except httpx.TimeoutException:
            raise MCPTimeoutError(method, self.config.timeout, self.server_name)
        except httpx.HTTPError as e:
            raise MCPTransportError(self.server_name, str(e), "http")

    async def _after_unauthorized(
        self, response: httpx.Response, request: Dict[str, Any]
    ) -> httpx.Response:
        """A 401: retry once with a refreshed token, else say how to log in."""
        from joshu.mcp import oauth

        assert self._client is not None and self.config.url
        self.auth_challenge = response.headers.get("www-authenticate", "")
        if self._uses_oauth(resolve_headers(self.config)):
            token = await asyncio.to_thread(oauth.refresh, self.server_name)
            if token:
                self._client.headers["Authorization"] = f"Bearer {token}"
                retried = await self._client.post(
                    self.config.url, json=request, headers=self._session_headers()
                )
                if retried.status_code != 401:
                    return retried
        raise MCPConnectionError(
            self.server_name,
            f"the server needs a login: run `joshu mcp login {self.server_name}` "
            "(or configure an Authorization header)",
        )

    async def _handle_sse_response(self, response: httpx.Response) -> Dict[str, Any]:
        """
        Handle Server-Sent Events response.

        Args:
            response: HTTP response with SSE content.

        Returns:
            Final result from SSE stream.
        """
        result = {}

        async for line in response.aiter_lines():
            if line.startswith("data: "):
                data = line[6:]
                try:
                    event = json.loads(data)

                    # Check for final result
                    if "result" in event:
                        result = event["result"]
                    elif "error" in event:
                        error = event["error"]
                        raise MCPTransportError(
                            self.server_name, error.get("message", "Unknown error"), "sse"
                        )

                except json.JSONDecodeError:
                    logger.warning(f"Invalid SSE JSON: {data}")

        return result

    async def _send_notification(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        if not self._client:
            return

        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }

        try:
            await self._client.post(
                self.config.url,
                json=notification,
                headers=self._session_headers(),
            )
        except Exception as e:
            logger.warning(f"Failed to send notification to {self.server_name}: {e}")


class SSETransport(HTTPTransport):
    """
    The older HTTP+SSE transport: a GET event stream carries the replies, and
    requests are POSTed to the URL its `endpoint` event names. Falls back to
    streamable HTTP when the server doesn't open such a stream.
    """

    def __init__(
        self,
        config: MCPServerConfig,
        http_transport: Optional[httpx.AsyncBaseTransport] = None,
    ):
        super().__init__(config, http_transport)
        self._endpoint: Optional[str] = None
        self._pending: Dict[Any, "asyncio.Future[Dict[str, Any]]"] = {}
        self._reader: Optional["asyncio.Task[None]"] = None
        self._stream_response: Optional[httpx.Response] = None

    async def connect(self) -> bool:
        if self._connected:
            return True
        if not self.config.url:
            raise MCPConnectionError(self.server_name, "No URL specified for SSE transport")
        self._client = self._new_client("text/event-stream")
        try:
            endpoint_found = asyncio.get_running_loop().create_future()
            self._reader = asyncio.create_task(self._read_stream(endpoint_found))
            self._endpoint = await asyncio.wait_for(endpoint_found, self.config.timeout)
        except Exception as e:
            logger.info(
                f"{self.server_name}: no SSE endpoint ({e}); trying streamable HTTP instead"
            )
            await self._close_stream()
            await self._client.aclose()
            self._client = None
            self._endpoint = None
            return await super().connect()
        try:
            await self._initialize()
            await self._send_notification("notifications/initialized", {})
        except Exception as e:
            await self.disconnect()
            raise MCPConnectionError(self.server_name, str(e))
        logger.info(f"Connected to MCP server: {self.server_name} at {self.config.url} (SSE)")
        return True

    async def _read_stream(self, endpoint_found: "asyncio.Future[str]") -> None:
        assert self._client is not None and self.config.url
        try:
            async with self._client.stream("GET", self.config.url) as response:
                self._stream_response = response
                kind = response.headers.get("content-type", "")
                if response.status_code >= 400 or "text/event-stream" not in kind:
                    raise MCPConnectionError(
                        self.server_name, f"GET answered {response.status_code} {kind}"
                    )
                event, data = "message", []
                async for line in response.aiter_lines():
                    if line.startswith("event:"):
                        event = line[6:].strip()
                    elif line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif not line.strip() and data:
                        self._dispatch(event, "\n".join(data), endpoint_found)
                        event, data = "message", []
        except Exception as e:
            if not endpoint_found.done():
                endpoint_found.set_exception(e)
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(MCPTransportError(self.server_name, str(e), "sse"))
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(
                        MCPTransportError(self.server_name, "SSE stream closed", "sse")
                    )

    def _dispatch(self, event: str, data: str, endpoint_found: "asyncio.Future[str]") -> None:
        if event == "endpoint":
            if not endpoint_found.done():
                endpoint_found.set_result(urljoin(self.config.url or "", data))
            return
        try:
            message = json.loads(data)
        except ValueError:
            logger.warning(f"Invalid SSE JSON from {self.server_name}: {data[:200]}")
            return
        future = self._pending.pop(message.get("id"), None) if isinstance(message, dict) else None
        if future is not None and not future.done():
            future.set_result(message)

    async def _send_request(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if self._endpoint is None:
            return await super()._send_request(method, params)
        if not self._client:
            raise MCPTransportError(self.server_name, "Not connected", "sse")
        request_id = next(self._ids)
        future: "asyncio.Future[Dict[str, Any]]" = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        request = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        try:
            response = await self._client.post(self._endpoint, json=request)
            response.raise_for_status()
            message = await asyncio.wait_for(future, self.config.timeout)
        except asyncio.TimeoutError:
            raise MCPTimeoutError(method, self.config.timeout, self.server_name)
        except httpx.HTTPError as e:
            raise MCPTransportError(self.server_name, str(e), "sse")
        finally:
            self._pending.pop(request_id, None)
        if "error" in message:
            error = message["error"] or {}
            raise MCPTransportError(self.server_name, error.get("message", "Unknown error"), "sse")
        return message.get("result", {})

    async def _send_notification(self, method: str, params: Dict[str, Any]) -> None:
        if self._endpoint is None:
            return await super()._send_notification(method, params)
        if not self._client:
            return
        try:
            await self._client.post(
                self._endpoint, json={"jsonrpc": "2.0", "method": method, "params": params}
            )
        except Exception as e:
            logger.warning(f"Failed to send notification to {self.server_name}: {e}")

    async def _close_stream(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except BaseException:
                pass
            self._reader = None

    async def disconnect(self) -> None:
        if self._endpoint is None:
            return await super().disconnect()
        await self._close_stream()
        if self._client:
            try:
                await self._client.aclose()
            except Exception as e:
                logger.warning(f"Error closing SSE client for {self.server_name}: {e}")
            self._client = None
        self._endpoint = None
        self._connected = False
        logger.info(f"Disconnected from MCP server: {self.server_name}")
