"""
MCP Stdio Transport.

Transport implementation for MCP servers running as subprocesses
communicating via stdin/stdout using JSON-RPC.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Dict, Optional

from joshu._version import __version__
from joshu.mcp.exceptions import (
    MCPConnectionError,
    MCPTimeoutError,
    MCPTransportError,
)
from joshu.mcp.schemas import MCPServerConfig
from joshu.mcp.transports.base import MCPTransport

logger = logging.getLogger(__name__)


class StdioTransport(MCPTransport):
    """
    Stdio transport for MCP servers.

    Spawns a subprocess and communicates via JSON-RPC over stdin/stdout.
    """

    def __init__(self, config: MCPServerConfig):
        """
        Initialize the Stdio transport.

        Args:
            config: Server configuration with command and args.
        """
        super().__init__(config)
        self._process: Optional[asyncio.subprocess.Process] = None
        self._request_id = 0
        self._pending_requests: Dict[int, asyncio.Future] = {}
        self._read_task: Optional[asyncio.Task] = None

    async def connect(self) -> bool:
        """
        Start the MCP server subprocess and initialize the connection.

        Returns:
            True if connection successful.

        Raises:
            MCPConnectionError: If subprocess fails to start.
        """
        if self._connected:
            return True

        if not self.config.command:
            raise MCPConnectionError(self.server_name, "No command specified for stdio transport")

        try:
            from joshu.core.secrets import child_environment

            env = child_environment()
            env.update(self.config.env)

            logger.info(f"Starting MCP server: {self.config.command} {' '.join(self.config.args)}")

            import sys

            # On Windows, commands like npx need shell execution
            # stderr isn't read: a server that logs a lot would fill the pipe and hang
            if sys.platform == "win32":
                # Shell execution handles .cmd/.bat scripts such as npx; quote the
                # parts so paths with spaces survive
                import subprocess

                full_command = subprocess.list2cmdline([self.config.command, *self.config.args])
                self._process = await asyncio.create_subprocess_shell(
                    full_command,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )
            else:
                self._process = await asyncio.create_subprocess_exec(
                    self.config.command,
                    *self.config.args,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=env,
                )

            self._read_task = asyncio.create_task(self._read_loop())

            result = await self._send_request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {
                        "name": "joshu",
                        "version": __version__,
                    },
                },
            )

            self._server_info = result
            self._connected = True

            await self._send_notification("notifications/initialized", {})

            logger.info(f"Connected to MCP server: {self.server_name}")
            return True

        except BaseException as e:
            await self.disconnect()
            if isinstance(e, MCPConnectionError):
                raise
            if isinstance(e, Exception):
                logger.error(f"Failed to start MCP server {self.server_name}: {e}")
                raise MCPConnectionError(self.server_name, str(e)) from e
            raise

    def _fail_pending_requests(self, error: Exception) -> None:
        """Fail and clear all pending request futures."""
        pending = list(self._pending_requests.values())
        self._pending_requests.clear()
        for future in pending:
            if not future.done():
                future.set_exception(error)

    async def disconnect(self) -> None:
        """Stop the subprocess and clean up."""
        if self._read_task:
            self._read_task.cancel()
            try:
                await self._read_task
            except (asyncio.CancelledError, Exception):
                pass
            self._read_task = None

        self._fail_pending_requests(
            MCPTransportError(self.server_name, "Transport disconnected", "stdio")
        )

        if self._process:
            try:
                if self._process.returncode is None:
                    self._process.terminate()
                    await asyncio.wait_for(self._process.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                try:
                    self._process.kill()
                    await self._process.wait()
                except ProcessLookupError:
                    pass
            except ProcessLookupError:
                pass
            except Exception as e:
                logger.warning(f"Error stopping MCP server {self.server_name}: {e}")
            # Close the pipes now; left to garbage collection after the event
            # loop stops, they print "I/O operation on closed pipe" at exit
            transport = getattr(self._process, "_transport", None)
            if transport is not None:
                try:
                    transport.close()
                except Exception:
                    pass
            self._process = None

        self._connected = False
        self._server_info = None
        logger.info(f"Disconnected from MCP server: {self.server_name}")

    async def _read_loop(self) -> None:
        """Background task to read responses from the subprocess."""
        if not self._process or not self._process.stdout:
            self._connected = False
            self._fail_pending_requests(
                MCPTransportError(self.server_name, "Subprocess stdout unavailable", "stdio")
            )
            return

        failure_reason = "MCP server closed stdout unexpectedly (EOF)"
        try:
            while True:
                line = await self._process.stdout.readline()
                if not line:
                    logger.debug(f"MCP server {self.server_name} stdout reached EOF")
                    break

                try:
                    message = json.loads(line.decode("utf-8"))
                    await self._handle_message(message)
                except json.JSONDecodeError as e:
                    logger.warning(f"Invalid JSON from MCP server: {e}")

        except asyncio.CancelledError:
            failure_reason = "Transport disconnected"
            raise
        except Exception as e:
            logger.error(f"Error reading from MCP server: {e}")
            failure_reason = str(e)
        finally:
            self._connected = False
            self._fail_pending_requests(
                MCPTransportError(self.server_name, failure_reason, "stdio")
            )

    async def _handle_message(self, message: Dict[str, Any]) -> None:
        """Handle an incoming message from the server."""
        if "id" in message:
            # This is a response to a request
            request_id = message["id"]
            if request_id in self._pending_requests:
                future = self._pending_requests.pop(request_id)
                if future.done():
                    return

                if "error" in message:
                    error = message["error"]
                    future.set_exception(
                        MCPTransportError(
                            self.server_name, error.get("message", "Unknown error"), "stdio"
                        )
                    )
                else:
                    future.set_result(message.get("result", {}))
        else:
            # This is a notification
            method = message.get("method", "")
            logger.debug(f"Received notification from {self.server_name}: {method}")

    async def _send_request(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> Dict[str, Any]:
        """
        Send a JSON-RPC request and wait for response.

        Args:
            method: RPC method name.
            params: Method parameters.

        Returns:
            Response result.

        Raises:
            MCPTransportError: If request fails.
            MCPTimeoutError: If request times out.
        """
        if not self._process or not self._process.stdin:
            raise MCPTransportError(self.server_name, "Not connected", "stdio")

        if self._read_task is not None and self._read_task.done():
            raise MCPTransportError(self.server_name, "MCP server process is not running", "stdio")

        self._request_id += 1
        request_id = self._request_id

        request = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }

        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending_requests[request_id] = future

        try:
            message = json.dumps(request) + "\n"
            self._process.stdin.write(message.encode("utf-8"))
            await self._process.stdin.drain()

            result = await asyncio.wait_for(future, timeout=self.config.timeout)
            return result

        except asyncio.TimeoutError:
            self._pending_requests.pop(request_id, None)
            raise MCPTimeoutError(method, self.config.timeout, self.server_name)
        except MCPTransportError:
            self._pending_requests.pop(request_id, None)
            raise
        except Exception as e:
            self._pending_requests.pop(request_id, None)
            raise MCPTransportError(self.server_name, str(e), "stdio")

    async def _send_notification(
        self,
        method: str,
        params: Dict[str, Any],
    ) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        if not self._process or not self._process.stdin:
            return

        notification = {
            "jsonrpc": "2.0",
            "method": method,
            "params": params,
        }

        message = json.dumps(notification) + "\n"
        self._process.stdin.write(message.encode("utf-8"))
        await self._process.stdin.drain()
