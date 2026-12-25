"""`joshu ide`: CLI subcommands for IDE / VS Code companion integration."""

from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console

from .presenters import print_ide_result

ide_app = typer.Typer(help="Manage IDE / VS Code companion integration.", no_args_is_help=True)
console = Console()


@ide_app.command("status")
def ide_status_cmd() -> None:
    """Show IDE server connection status."""
    from joshu.commands.ide import ide_status

    print_ide_result(console, ide_status(), exit_on_error=True)


@ide_app.command("context")
def ide_context_cmd() -> None:
    """Display current IDE editor context."""
    from joshu.commands.ide import ide_context

    print_ide_result(console, ide_context(), exit_on_error=True)


@ide_app.command("enable")
def ide_enable_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
) -> None:
    """Enable IDE integration and start the local IDE server."""
    from joshu.commands.ide import ide_enable

    print_ide_result(console, ide_enable(workspace_path=workspace), exit_on_error=True)


@ide_app.command("disable")
def ide_disable_cmd() -> None:
    """Disable IDE integration and stop the local IDE server."""
    from joshu.commands.ide import ide_disable

    print_ide_result(console, ide_disable(), exit_on_error=True)


@ide_app.command("install")
def ide_install_cmd() -> None:
    """Install the Joshu VS Code companion extension."""
    from joshu.commands.ide import ide_install

    print_ide_result(console, ide_install(), exit_on_error=True)


@ide_app.command("start")
def ide_start_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Host address to bind."),
    port: int = typer.Option(0, "--port", help="Port to listen on (0 for dynamic)."),
) -> None:
    """Start the local IDE server."""
    from joshu.commands.ide import ide_start

    print_ide_result(
        console,
        ide_start(workspace_path=workspace, host=host, port=port),
        exit_on_error=True,
    )


@ide_app.command("serve")
def ide_serve_cmd(
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-w", help="Workspace directory path."
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Host address to bind."),
    port: int = typer.Option(0, "--port", help="Port to listen on (0 for dynamic)."),
) -> None:
    """Run the local IDE server in the foreground until interrupted."""
    import asyncio
    import os
    import threading

    from joshu.ide.server import get_ide_server

    server = get_ide_server()
    server.config.workspace_path = workspace or os.getcwd()
    server.config.host = host
    server.config.port = port

    async def _serve() -> None:
        try:
            bound_port = await server.start()
            console.print(
                f"IDE server listening on http://{host}:{bound_port} "
                f"(workspace: {server.config.workspace_path}). Press Ctrl+C to stop."
            )
            threading.Event().wait()
        except KeyboardInterrupt:
            console.print("\nStopping IDE server...")
        finally:
            await server.stop()

    asyncio.run(_serve())
