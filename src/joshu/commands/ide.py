"""
IDE CLI Command Handlers.

Provides CLI commands for managing IDE integration:
- joshu ide status - Show IDE connection status
- joshu ide context - Display current IDE context
- joshu ide install - Install VS Code extension
- joshu ide serve - Run IDE server in foreground
- joshu ide enable / disable / start - Manage in-process IDE server
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import List, Optional

from joshu.commands.types import (
    CommandActionReturn,
    ErrorActionReturn,
    MessageActionReturn,
)
from joshu.ide.client import get_ide_client
from joshu.ide.discovery import discover_ide_servers

logger = logging.getLogger(__name__)


def ide_status() -> CommandActionReturn:
    """
    Show IDE connection status.

    Returns:
        CommandActionReturn with status info.
    """
    try:
        servers = discover_ide_servers()

        if not servers:
            return MessageActionReturn(
                message="IDE Status: No IDE servers running\n\nStart with: joshu ide serve",
                message_type="info",
            )

        lines = ["IDE Status:"]
        for server in servers:
            state = "Connected" if server.is_alive() else "Disconnected"
            lines.append(f"  {state}  Port {server.port}")
            if server.workspace_path:
                lines.append(f"    Workspace: {server.workspace_path}")

        return MessageActionReturn(
            message="\n".join(lines),
            message_type="success",
            metadata={"servers": len(servers)},
        )

    except Exception as e:
        logger.error(f"IDE status failed: {e}")
        return ErrorActionReturn(
            error_message=f"Failed to get IDE status: {e}",
            error_code="IDE_STATUS_FAILED",
            recoverable=True,
        )


def ide_context() -> CommandActionReturn:
    """
    Display current IDE context.

    Returns:
        CommandActionReturn with context info.
    """
    try:
        client = get_ide_client()
        if not client:
            return MessageActionReturn(
                message="No IDE server connected. Start with: joshu ide serve",
                message_type="warning",
            )

        context = client.get_context()
        if not context:
            return ErrorActionReturn(
                error_message="Failed to get IDE context",
                error_code="CONTEXT_FAILED",
                recoverable=True,
            )

        lines = ["IDE Context:"]

        if context.workspace_path:
            lines.append(f"  Workspace: {context.workspace_path}")

        if context.active_file:
            lines.append(f"  Active File: {context.active_file}")
            if context.cursor_position:
                pos = context.cursor_position
                lines.append(f"  Cursor: Line {pos.line}, Column {pos.column}")

        if context.recent_files:
            lines.append("  Recent Files:")
            for f in context.recent_files[:5]:
                name = Path(f.path).name if hasattr(f, "path") else f.get("path", "")
                lines.append(f"    - {name}")

        if context.selected_text:
            preview = context.selected_text[:100]
            if len(context.selected_text) > 100:
                preview += "..."
            lines.append(f"  Selection: {preview}")

        return MessageActionReturn(
            message="\n".join(lines),
            message_type="info",
            metadata={"context": context.to_dict()},
        )

    except Exception as e:
        logger.error(f"IDE context failed: {e}")
        return ErrorActionReturn(
            error_message=f"Failed to get IDE context: {e}",
            error_code="CONTEXT_FAILED",
            recoverable=True,
        )


def ide_start(
    workspace_path: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 0,
) -> CommandActionReturn:
    """
    Start the IDE server.

    Args:
        workspace_path: Optional workspace path.
        host: Host interface to bind (default: 127.0.0.1).
        port: Port to listen on (0 for dynamic assignment).

    Returns:
        CommandActionReturn with result.
    """
    try:
        from joshu.ide.server import get_ide_server

        server = get_ide_server()

        if server.is_running:
            return MessageActionReturn(
                message=f"IDE server already running on port {server.port}",
                message_type="info",
            )

        workspace = workspace_path or os.getcwd()
        server.config.workspace_path = workspace
        server.config.host = host
        server.config.port = port

        # A thread in this process (start_sync doesn't touch the event loop)
        bound_port = server.start_sync()

        return MessageActionReturn(
            message=f"✓ IDE server started on port {bound_port}\n\nWorkspace: {workspace}",
            message_type="success",
            metadata={"port": bound_port, "workspace": workspace},
        )

    except Exception as e:
        logger.error(f"IDE start failed: {e}")
        return ErrorActionReturn(
            error_message=f"Failed to start IDE server: {e}",
            error_code="START_FAILED",
            recoverable=True,
        )


def ide_enable(
    workspace_path: Optional[str] = None,
    host: str = "127.0.0.1",
    port: int = 0,
) -> CommandActionReturn:
    """Enable IDE integration by starting the IDE server if not already running."""
    return ide_start(workspace_path=workspace_path, host=host, port=port)


def ide_disable() -> CommandActionReturn:
    """Disable IDE integration by stopping the running IDE server in this process."""
    try:
        from joshu.ide.server import get_ide_server

        server = get_ide_server()
        if not server.is_running:
            return MessageActionReturn(
                message="IDE server is not running.",
                message_type="info",
            )

        server.stop_sync()

        return MessageActionReturn(
            message="IDE server stopped.",
            message_type="success",
        )
    except Exception as e:
        logger.error(f"IDE disable failed: {e}")
        return ErrorActionReturn(
            error_message=f"Failed to stop IDE server: {e}",
            error_code="STOP_FAILED",
            recoverable=True,
        )


def _get_extension_dir() -> Path:
    """Return the local VS Code companion extension source directory."""
    return Path(__file__).parent.parent.parent.parent / "packages" / "vscode-joshu-companion"


def _find_extension_vsix(extension_dir: Path) -> Optional[Path]:
    """Return the newest packaged `.vsix` inside `extension_dir` or `extension_dir/dist`."""
    candidates: List[Path] = []
    for search_dir in (extension_dir, extension_dir / "dist"):
        if search_dir.is_dir():
            candidates.extend(p for p in search_dir.glob("*.vsix") if p.is_file())
    if not candidates:
        return None
    return max(candidates, key=lambda p: (p.stat().st_mtime, p.name))


def ide_install() -> CommandActionReturn:
    """
    Install the VS Code extension.

    Returns:
        CommandActionReturn with result.
    """
    try:
        # Check if VS Code CLI is available
        vscode_cli = None
        for cmd in ["code", "code-insiders"]:
            try:
                result = subprocess.run(
                    [cmd, "--version"],
                    capture_output=True,
                    timeout=5,
                )
                if result.returncode == 0:
                    vscode_cli = cmd
                    break
            except Exception:
                continue

        if not vscode_cli:
            return MessageActionReturn(
                message="VS Code CLI not found.\n\n"
                "Install manually:\n"
                "1. Open VS Code\n"
                "2. Go to Extensions (Ctrl+Shift+X)\n"
                "3. Search for 'Joshu IDE Companion'\n"
                "4. Click Install",
                message_type="warning",
            )

        extension_path = _get_extension_dir()

        if extension_path.exists():
            vsix_path = _find_extension_vsix(extension_path)
            if vsix_path is None:
                return MessageActionReturn(
                    message=(
                        "No packaged .vsix extension found in "
                        f"{extension_path} (or {extension_path / 'dist'}).\n\n"
                        "VS Code cannot install directly from the raw source directory. "
                        "Package the extension first:\n"
                        f"  cd {extension_path}\n"
                        "  npm install && npx vsce package\n\n"
                        "Then re-run `joshu ide install` or install the generated .vsix directly:\n"
                        f"  {vscode_cli} --install-extension <path-to-joshu-ide-companion.vsix>"
                    ),
                    message_type="warning",
                    metadata={"extension_dir": str(extension_path)},
                )

            result = subprocess.run(
                [vscode_cli, "--install-extension", str(vsix_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )

            if result.returncode == 0:
                return MessageActionReturn(
                    message=f"✓ Joshu IDE Companion extension installed ({vsix_path.name})!\n\n"
                    "Restart VS Code to activate.",
                    message_type="success",
                    metadata={"vsix": str(vsix_path)},
                )
            else:
                stderr_msg = result.stderr if isinstance(result.stderr, str) else str(result.stderr)
                return ErrorActionReturn(
                    error_message=f"Installation failed: {stderr_msg}",
                    error_code="INSTALL_FAILED",
                    recoverable=True,
                )
        else:
            return MessageActionReturn(
                message="Extension package not found.\n\n"
                "Install from marketplace:\n"
                "1. Open VS Code Extensions\n"
                "2. Search 'Joshu IDE Companion'\n"
                "3. Click Install",
                message_type="info",
            )

    except Exception as e:
        logger.error(f"IDE install failed: {e}")
        return ErrorActionReturn(
            error_message=f"Installation failed: {e}",
            error_code="INSTALL_FAILED",
            recoverable=True,
        )


def handle_ide_command(
    subcommand: str = "status", args: Optional[List[str]] = None
) -> CommandActionReturn:
    """Dispatch `/ide` or `joshu ide` subcommands."""
    sub = (subcommand or "status").strip().lower()
    extra = args or []
    if sub == "status":
        return ide_status()
    if sub == "context":
        return ide_context()
    if sub in ("enable", "start"):
        workspace = extra[0] if extra else None
        return ide_enable(workspace_path=workspace)
    if sub in ("disable", "stop"):
        return ide_disable()
    if sub == "install":
        return ide_install()
    return MessageActionReturn(
        message="Usage: /ide [status | context | enable | disable | install]",
        message_type="info",
    )
