"""
MCP Transport Base Class.

Abstract base class for MCP transport implementations.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional

from joshu.mcp.exceptions import MCPToolExecutionError
from joshu.mcp.schemas import (
    MCPContentBlock,
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerConfig,
    MCPToolDefinition,
    MCPToolResult,
)

logger = logging.getLogger(__name__)


class MCPTransport(ABC):
    """
    Abstract base class for MCP transports.

    Transports handle the low-level communication with MCP servers,
    including connection management and JSON-RPC message handling.
    """

    def __init__(self, config: MCPServerConfig):
        """
        Initialize the transport.

        Args:
            config: Server configuration
        """
        self.config = config
        self._connected = False
        self._server_info: Optional[Dict[str, Any]] = None

    @property
    def is_connected(self) -> bool:
        """Return True if connected to the server."""
        return self._connected

    @property
    def server_name(self) -> str:
        """Return the server name."""
        return self.config.name

    @abstractmethod
    async def connect(self) -> bool:
        """
        Establish connection to the MCP server.

        Returns:
            True if connection successful, False otherwise.

        Raises:
            MCPConnectionError: If connection fails.
        """
        pass

    @abstractmethod
    async def disconnect(self) -> None:
        """
        Close connection to the MCP server.

        This should clean up all resources (processes, connections).
        """
        pass

    @abstractmethod
    async def _send_request(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Send a JSON-RPC request to the MCP server and return the result payload.

        Args:
            method: JSON-RPC method name.
            params: Request parameters.

        Returns:
            Response result dictionary.

        Raises:
            MCPTransportError: If request fails.
            MCPTimeoutError: If request times out.
        """
        pass

    async def list_tools(self) -> List[MCPToolDefinition]:
        """
        Get list of available tools from the server.

        Returns:
            List of tool definitions.

        Raises:
            MCPTransportError: If request fails.
        """
        result = await self._send_request("tools/list", {})
        tools = [
            MCPToolDefinition.from_mcp_response(tool_data, self.server_name)
            for tool_data in (result or {}).get("tools", [])
        ]
        logger.debug(f"Server {self.server_name} has {len(tools)} tools")
        return tools

    async def call_tool(
        self,
        name: str,
        arguments: Dict[str, Any],
    ) -> MCPToolResult:
        """
        Execute a tool on the MCP server.

        Args:
            name: Name of the tool to execute.
            arguments: Tool arguments.

        Returns:
            Tool execution result.

        Raises:
            MCPToolExecutionError: If tool execution fails.
        """
        try:
            result = await self._send_request(
                "tools/call",
                {
                    "name": name,
                    "arguments": arguments,
                },
            )
            payload = result or {}
            content_blocks = [
                MCPContentBlock.from_mcp_response(block) for block in payload.get("content", [])
            ]
            text_content = "\n".join(block.get_text_content() for block in content_blocks)
            is_error = payload.get("isError", False)

            return MCPToolResult(
                success=not is_error,
                content=text_content if text_content else payload.get("content"),
                error=text_content if is_error else None,
                tool_name=name,
                server_name=self.server_name,
                is_error=is_error,
            )
        except Exception as e:
            logger.error(f"Tool execution failed: {name} on {self.server_name}: {e}")
            raise MCPToolExecutionError(name, str(e), self.server_name)

    async def list_resources(self) -> List[MCPResourceDefinition]:
        """
        Get list of available resources from the server.

        Returns:
            List of resource definitions.

        Raises:
            MCPTransportError: If request fails.
        """
        result = await self._send_request("resources/list", {})
        return [
            MCPResourceDefinition.from_mcp_response(resource_data, self.server_name)
            for resource_data in (result or {}).get("resources", [])
        ]

    async def read_resource(self, uri: str) -> Any:
        """
        Read a resource from the server.

        Args:
            uri: Resource URI to read.

        Returns:
            Resource content.

        Raises:
            MCPTransportError: If request fails.
        """
        result = await self._send_request("resources/read", {"uri": uri})
        contents = (result or {}).get("contents", [])
        if contents:
            first = contents[0]
            if first.get("text"):
                return first["text"]
            elif first.get("blob"):
                return first["blob"]
        return None

    async def list_prompts(self) -> List[MCPPromptDefinition]:
        """
        Get list of available prompts from the server.

        Returns:
            List of prompt definitions.

        Raises:
            MCPTransportError: If request fails.
        """
        result = await self._send_request("prompts/list", {})
        return [
            MCPPromptDefinition.from_mcp_response(prompt_data, self.server_name)
            for prompt_data in (result or {}).get("prompts", [])
        ]

    async def get_prompt(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Optional[str]:
        """
        Get a prompt from the server.

        Args:
            name: Prompt name.
            arguments: Prompt arguments.

        Returns:
            Prompt content or None if not found.
        """
        result = await self._send_request(
            "prompts/get", {"name": name, "arguments": arguments or {}}
        )
        parts = []
        for message in (result or {}).get("messages", []):
            content = message.get("content") or {}
            if isinstance(content, dict) and content.get("type") == "text":
                parts.append(str(content.get("text", "")))
            elif isinstance(content, dict) and content.get("type") == "resource":
                resource = content.get("resource") or {}
                parts.append(str(resource.get("text", "")))
            elif isinstance(content, str):
                parts.append(content)
        return "\n\n".join(p for p in parts if p) or None

    async def ping(self) -> bool:
        """
        Check if the server is responsive.

        Returns:
            True if server responds, False otherwise.
        """
        try:
            # Try to list tools as a connectivity check
            await self.list_tools()
            return True
        except Exception:
            return False

    def get_server_info(self) -> Optional[Dict[str, Any]]:
        """
        Get server information from initialization.

        Returns:
            Server info dict or None if not connected.
        """
        return self._server_info

    async def __aenter__(self) -> "MCPTransport":
        """Async context manager entry."""
        await self.connect()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        """Async context manager exit."""
        await self.disconnect()
