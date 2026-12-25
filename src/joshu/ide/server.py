"""
IDE Server.

Python-based HTTP server for IDE integration.
Receives context updates from VS Code extension and manages diffs.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)

# Default server configuration
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 0  # Dynamic port assignment


@dataclass
class ServerConfig:
    """IDE server configuration."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    workspace_path: str = ""


@dataclass
class IdeContext:
    """Current IDE context."""

    workspace_path: str = ""
    recent_files: List[Dict[str, Any]] = field(default_factory=list)
    active_file: Optional[str] = None
    cursor_line: int = 0
    cursor_column: int = 0
    selected_text: str = ""
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat())

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary."""
        return {
            "workspace_path": self.workspace_path,
            "recent_files": self.recent_files,
            "active_file": self.active_file,
            "cursor_position": {"line": self.cursor_line, "column": self.cursor_column},
            "selected_text": self.selected_text,
            "updated_at": self.updated_at,
        }


@dataclass
class DiffProposal:
    """A proposed file modification."""

    proposal_id: str
    file_path: str
    original_content: str
    proposed_content: str
    description: str = ""
    status: str = "pending"  # pending, accepted, rejected, cancelled
    created_at: str = field(default_factory=lambda: datetime.now().isoformat())
    decided: threading.Event = field(default_factory=threading.Event, repr=False)

    def summary(self) -> Dict[str, Any]:
        return {
            "proposal_id": self.proposal_id,
            "file_path": self.file_path,
            "description": self.description,
            "status": self.status,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            **self.summary(),
            "original_content": self.original_content,
            "proposed_content": self.proposed_content,
        }


class IDEServer:
    """
    Python-based IDE server.

    Provides HTTP endpoints for:
    - Receiving context updates from VS Code
    - Managing diff proposals
    - Serving IDE state to Joshu CLI
    """

    def __init__(self, config: Optional[ServerConfig] = None):
        """Initialize the IDE server."""
        self.config = config or ServerConfig()
        self.context = IdeContext()
        self.proposals: Dict[str, DiffProposal] = {}
        self._lock = threading.Lock()
        self._server = None
        self._port: int = 0
        self._running = False
        # When the editor extension last talked to the server (time.monotonic)
        self.extension_seen: float = 0.0
        self._callbacks: Dict[str, List[Callable]] = {
            "context_update": [],
            "diff_accepted": [],
            "diff_rejected": [],
        }

    @property
    def port(self) -> int:
        """Get the server port."""
        return self._port

    @property
    def is_running(self) -> bool:
        """Check if server is running."""
        return self._running

    def on(self, event: str, callback: Callable) -> None:
        """Register an event callback."""
        if event in self._callbacks:
            self._callbacks[event].append(callback)

    def _emit(self, event: str, data: Any = None) -> None:
        """Emit an event to callbacks."""
        for callback in self._callbacks.get(event, []):
            try:
                callback(data)
            except Exception as e:
                logger.error(f"Callback error for {event}: {e}")

    def extension_connected(self, within: float = 60.0) -> bool:
        """Whether an editor extension has talked to the server recently."""
        return (
            self._running
            and self.extension_seen > 0
            and time.monotonic() - self.extension_seen < within
        )

    def propose(
        self, file_path: str, original: str, proposed: str, description: str = ""
    ) -> DiffProposal:
        """Offer a change for review in the editor (see wait)."""
        proposal = DiffProposal(
            proposal_id=secrets.token_urlsafe(8),
            file_path=file_path,
            original_content=original,
            proposed_content=proposed,
            description=description,
        )
        # Keep the last decided proposals only
        with self._lock:
            for old_id in [p.proposal_id for p in self.proposals.values() if p.status != "pending"][
                :-20
            ]:
                del self.proposals[old_id]
            self.proposals[proposal.proposal_id] = proposal
        return proposal

    def wait(self, proposal: DiffProposal, timeout: Optional[float] = None) -> str:
        """Block until the proposal is accepted or rejected; its status ("pending" on timeout)."""
        proposal.decided.wait(timeout)
        with self._lock:
            return proposal.status

    def cancel(self, proposal: DiffProposal) -> None:
        """Withdraw a proposal (answered in the terminal instead)."""
        with self._lock:
            if proposal.status == "pending":
                proposal.status = "cancelled"
                proposal.decided.set()

    async def start(self) -> int:
        """
        Start the IDE server.

        Returns:
            The port the server is listening on.
        """
        return self.start_sync()

    def start_sync(self) -> int:
        """Start the server in a background thread; the port it listens on."""
        import http.server
        import socketserver
        import threading

        server_instance = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _authorized(self) -> bool:
                auth = self.headers.get("Authorization", "")
                if auth.startswith("Bearer ") and hmac.compare_digest(
                    auth[7:].encode(), server_instance.config.token.encode()
                ):
                    return True
                self.send_response(401)
                self.end_headers()
                return False

            def do_POST(self):
                if not self._authorized():
                    return

                content_length = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(content_length).decode("utf-8")

                try:
                    data = json.loads(body) if body else {}
                except json.JSONDecodeError:
                    data = {}

                status = 200
                if self.path == "/context":
                    server_instance.extension_seen = time.monotonic()
                    server_instance._update_context(data)
                    response: Dict[str, Any] = {"status": "ok"}
                elif self.path == "/diff/propose":
                    proposal = server_instance.propose(
                        data.get("file_path", ""),
                        data.get("original_content", ""),
                        data.get("proposed_content", ""),
                        data.get("description", ""),
                    )
                    response = {"proposal_id": proposal.proposal_id}
                elif self.path.startswith("/diff/") and self.path.endswith("/accept"):
                    proposal_id = self.path.split("/")[2]
                    ok = server_instance._accept_diff(proposal_id)
                    response = {"status": "accepted"} if ok else {"error": "not pending"}
                    status = 200 if ok else 409
                elif self.path.startswith("/diff/") and self.path.endswith("/reject"):
                    proposal_id = self.path.split("/")[2]
                    ok = server_instance._reject_diff(proposal_id)
                    response = {"status": "rejected"} if ok else {"error": "not pending"}
                    status = 200 if ok else 409
                else:
                    response, status = {"error": "not found"}, 404

                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def do_GET(self):
                # The context holds selected code and file paths: only /health is open
                if self.path != "/health" and not self._authorized():
                    return
                status = 200
                if self.path == "/context":
                    with server_instance._lock:
                        response: Dict[str, Any] = server_instance.context.to_dict()
                elif self.path == "/health":
                    response = {"status": "healthy", "port": server_instance._port}
                elif self.path == "/diff/pending":
                    # The extension polls this: it is connected
                    server_instance.extension_seen = time.monotonic()
                    with server_instance._lock:
                        response = {
                            "proposals": [
                                p.summary()
                                for p in server_instance.proposals.values()
                                if p.status == "pending"
                            ]
                        }
                elif self.path.startswith("/diff/") and self.path.count("/") == 2:
                    with server_instance._lock:
                        found = server_instance.proposals.get(self.path.split("/")[2])
                        if found is None:
                            response, status = {"error": "not found"}, 404
                        else:
                            response = found.to_dict()
                else:
                    response, status = {"error": "not found"}, 404

                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(response).encode())

            def log_message(self, format, *args):
                pass  # Suppress logging

        # Threads: a request waiting on one connection can't block the others
        server = socketserver.ThreadingTCPServer((self.config.host, self.config.port), Handler)
        server.daemon_threads = True
        self._port = server.server_address[1]
        self._running = True
        self._server = server

        self._write_server_info()

        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        logger.info(f"IDE server started on {self.config.host}:{self._port}")
        return self._port

    def _update_context(self, data: Dict[str, Any]) -> None:
        """Update IDE context from incoming data."""
        with self._lock:
            if "workspace_path" in data or "workspacePath" in data:
                self.context.workspace_path = data.get(
                    "workspace_path", data.get("workspacePath", "")
                )
            if "recent_files" in data or "recentFiles" in data:
                recent = data.get("recent_files", data.get("recentFiles", []))
                self.context.recent_files = list(recent)[:10]  # Limit to 10
            if "active_file" in data or "activeFile" in data:
                self.context.active_file = data.get("active_file", data.get("activeFile"))
            if "cursor_position" in data or "cursorPosition" in data:
                pos = data.get("cursor_position") or data.get("cursorPosition") or {}
                self.context.cursor_line = pos.get("line", 0)
                self.context.cursor_column = pos.get("column", 0)
            if "selected_text" in data or "selectedText" in data:
                # Limit selected text to 16KB
                selected = data.get("selected_text", data.get("selectedText", "")) or ""
                self.context.selected_text = selected[:16384]

            self.context.updated_at = datetime.now().isoformat()
            context = self.context
        self._emit("context_update", context)

    def _accept_diff(self, proposal_id: str) -> bool:
        """Accept a pending diff proposal; False if there is none."""
        with self._lock:
            proposal = self.proposals.get(proposal_id)
            if proposal is None or proposal.status != "pending":
                return False
            proposal.status = "accepted"
            proposal.decided.set()
        self._emit("diff_accepted", proposal)
        return True

    def _reject_diff(self, proposal_id: str) -> bool:
        """Reject a pending diff proposal; False if there is none."""
        with self._lock:
            proposal = self.proposals.get(proposal_id)
            if proposal is None or proposal.status != "pending":
                return False
            proposal.status = "rejected"
            proposal.decided.set()
        self._emit("diff_rejected", proposal)
        return True

    def _write_server_info(self) -> None:
        """Write server info to temp file for discovery."""
        info = {
            "port": self._port,
            "token": self.config.token,
            "workspace_path": self.config.workspace_path,
            "pid": os.getpid(),
        }

        temp_dir = Path(tempfile.gettempdir())
        info_file = temp_dir / f"joshu-ide-server-{os.getpid()}-{self._port}.json"

        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(str(info_file), flags, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(info))
            logger.debug(f"Server info written to {info_file}")
        except Exception as e:
            logger.warning(f"Failed to write server info: {e}")

    async def stop(self) -> None:
        """Stop the IDE server."""
        self.stop_sync()

    def stop_sync(self) -> None:
        """Stop the IDE server (pending reviews are withdrawn)."""
        with self._lock:
            proposals = list(self.proposals.values())
        for proposal in proposals:
            self.cancel(proposal)
        self._running = False
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        temp_dir = Path(tempfile.gettempdir())
        info_file = temp_dir / f"joshu-ide-server-{os.getpid()}-{self._port}.json"
        try:
            info_file.unlink(missing_ok=True)
        except Exception:
            pass
        logger.info("IDE server stopped")


# Global server instance
_server: Optional[IDEServer] = None


def get_ide_server() -> IDEServer:
    """Get the global IDE server instance."""
    global _server
    if _server is None:
        _server = IDEServer()
    return _server


async def start_ide_server(workspace_path: str = "") -> int:
    """Start the global IDE server."""
    server = get_ide_server()
    server.config.workspace_path = workspace_path
    return await server.start()
