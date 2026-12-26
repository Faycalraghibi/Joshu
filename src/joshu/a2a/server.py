"""
A2A HTTP Server for exposing Joshu agent capabilities.

This module provides a FastAPI HTTP server with SSE streaming
for real-time agent communication.

NOTE: This module provides transport and orchestration only.
It must not introduce new agent logic or execution semantics.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from joshu import __version__
from joshu.a2a.event_bus import get_event_bus
from joshu.a2a.events import AgentExecutionEvent
from joshu.a2a.executor import TaskNotFoundError, get_agent_executor
from joshu.a2a.task import AgentSettings

logger = logging.getLogger(__name__)


# ============================================================================
# Request/Response Models
# ============================================================================


class CreateTaskRequest(BaseModel):
    """Request to create a new task."""

    message: str = Field(..., description="Initial user message")
    model: Optional[str] = Field(None, description="Model to use")
    target_directory: Optional[str] = Field(None, description="Working directory")
    tools_enabled: bool = Field(True, description="Enable tool calling")
    approval_mode: str = Field(
        "safe_only",
        description="safe_only (ask before edits and commands), accept_edits, plan (read-only) or bypass",
    )


class TaskResponse(BaseModel):
    """Response with task information."""

    task_id: str
    state: str
    created_at: str
    message: Optional[str] = None


class TaskMetadataResponse(BaseModel):
    """Response with task metadata."""

    task_id: str
    state: str
    created_at: str
    updated_at: str
    is_terminal: bool
    pending_confirmation: Optional[str] = None


class CancelRequest(BaseModel):
    """Request to cancel a task."""

    reason: str = Field("Canceled by user", description="Cancellation reason")


class CancelResponse(BaseModel):
    """Response to cancel request."""

    success: bool
    task_id: str
    message: str


class ConfirmationResponse(BaseModel):
    """Request to respond to confirmation."""

    call_id: str = Field(..., description="Tool call ID")
    response: str = Field(..., description="Response: proceed_once, cancel, cancel_task")


class ExecuteCommandRequest(BaseModel):
    """Request to execute a CLI command."""

    command: str = Field(..., description="Command name to execute")
    args: Dict[str, Any] = Field(default_factory=dict, description="Command arguments")
    workspace_path: Optional[str] = Field(None, description="Working directory")


class CommandArgumentInfo(BaseModel):
    """Information about a command argument."""

    name: str
    description: str
    type: str = "string"
    required: bool = False
    default: Any = None


class SubcommandInfo(BaseModel):
    """Information about a subcommand."""

    name: str
    description: str
    arguments: List[CommandArgumentInfo] = []


class CommandInfo(BaseModel):
    """Information about an available command."""

    name: str
    description: str
    arguments: List[CommandArgumentInfo] = []
    subcommands: List[SubcommandInfo] = []


class AgentSkill(BaseModel):
    """Something the agent can be asked to do (A2A AgentSkill)."""

    id: str
    name: str
    description: str
    tags: List[str] = []


class AgentCard(BaseModel):
    """The A2A agent card, plus the models this server is configured with."""

    name: str
    version: str
    description: str
    url: str = ""
    protocolVersion: str = "0.3.0"
    preferredTransport: str = "JSONRPC"
    capabilities: Dict[str, Any] = Field(default_factory=dict)
    defaultInputModes: List[str] = ["text/plain"]
    defaultOutputModes: List[str] = ["text/plain"]
    skills: List[AgentSkill] = []
    securitySchemes: Dict[str, Any] = Field(default_factory=dict)
    security: List[Dict[str, List[str]]] = []
    supported_models: List[str]


# ============================================================================
# Lifespan and App Setup
# ============================================================================


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan handler for startup/shutdown."""
    logger.info("A2A Server starting...")

    from joshu.a2a.commands.registry import register_default_commands

    register_default_commands()

    yield
    logger.info("A2A Server shutting down...")


# Create FastAPI app
app = FastAPI(
    title="Joshu A2A Server",
    description="Agent-to-Agent Communication Server for Joshu",
    version=__version__,
    lifespan=lifespan,
)

# The server runs an agent that edits files and runs commands, so every
# endpoint except discovery and health needs the bearer token, and browsers
# get no cross-origin access unless origins are listed explicitly.
PUBLIC_PATHS = {"/health", "/.well-known/agent-card.json", "/agent-card.json"}

_cors_origins = [o.strip() for o in os.getenv("JOSHU_A2A_CORS_ORIGINS", "").split(",") if o.strip()]
if _cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=_cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )


def server_token() -> Optional[str]:
    """The bearer token clients must send (JOSHU_A2A_TOKEN; set by run_server)."""
    return os.getenv("JOSHU_A2A_TOKEN") or None


@app.middleware("http")
async def require_token(request: Request, call_next):
    if request.method == "OPTIONS" or request.url.path in PUBLIC_PATHS:
        return await call_next(request)

    import hmac

    from fastapi.responses import JSONResponse

    token = server_token()
    supplied = request.headers.get("authorization", "")
    if not token or not hmac.compare_digest(supplied.encode(), f"Bearer {token}".encode()):
        return JSONResponse({"detail": "Missing or invalid bearer token"}, status_code=401)
    return await call_next(request)


# ============================================================================
# Task Endpoints
# ============================================================================


@app.post("/tasks", response_model=TaskResponse)
async def create_task(request: CreateTaskRequest) -> TaskResponse:
    """
    Create a new agent task.

    Creates a task in SUBMITTED state. Use /tasks/{id}/stream
    to execute and stream events.
    """
    executor = get_agent_executor()

    settings = AgentSettings(
        model=request.model or "default",
        target_directory=request.target_directory or ".",
        tools_enabled=request.tools_enabled,
        approval_mode=request.approval_mode,
    )

    task = await executor.create_task(request.message, settings)

    return TaskResponse(
        task_id=task.task_id,
        state=task.state.value,
        created_at=task.created_at.isoformat(),
        message="Task created successfully",
    )


# Declared before /tasks/{task_id}, which would otherwise capture "metadata"
@app.get("/tasks/metadata")
async def get_all_tasks_metadata() -> List[Dict[str, Any]]:
    """Get metadata for all active tasks."""
    executor = get_agent_executor()

    tasks_metadata = []
    for task_id in executor.list_active_tasks():
        try:
            metadata = executor.get_task_metadata(task_id)
            tasks_metadata.append(metadata)
        except TaskNotFoundError:
            pass

    return tasks_metadata


@app.get("/tasks/{task_id}", response_model=TaskMetadataResponse)
async def get_task(task_id: str) -> TaskMetadataResponse:
    """Get task metadata."""
    executor = get_agent_executor()

    try:
        metadata = executor.get_task_metadata(task_id)
        return TaskMetadataResponse(**metadata)
    except TaskNotFoundError:
        raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")


@app.get("/tasks/{task_id}/stream")
async def stream_task(task_id: str, request: Request) -> StreamingResponse:
    """
    Stream task execution events via SSE.

    Starts execution if task is in SUBMITTED state.
    Returns events until task reaches terminal state or client disconnects.
    """
    executor = get_agent_executor()

    # Verify task exists
    try:
        await executor.get_task(task_id)
    except TaskNotFoundError:
        raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")

    async def event_generator():
        """Generate SSE events."""
        try:
            async for event in executor.execute_task(task_id):
                # Check for client disconnect
                if await request.is_disconnected():
                    logger.info(f"Client disconnected for task {task_id}")
                    await executor.cancel_task(task_id, "Client disconnected")
                    break

                yield event.to_sse()

        except asyncio.CancelledError:
            logger.info(f"Stream cancelled for task {task_id}")
        except Exception as e:
            logger.error(f"Stream error for task {task_id}: {e}")
            error_event = AgentExecutionEvent.error(task_id, str(e))
            yield error_event.to_sse()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )


@app.post("/tasks/{task_id}/cancel", response_model=CancelResponse)
async def cancel_task(task_id: str, request: CancelRequest) -> CancelResponse:
    """Cancel a running task."""
    executor = get_agent_executor()

    success = await executor.cancel_task(task_id, request.reason)

    if not success:
        raise HTTPException(
            status_code=400,
            detail=f"Could not cancel task {task_id} - not found or already terminal",
        )

    return CancelResponse(
        success=True,
        task_id=task_id,
        message=f"Task canceled: {request.reason}",
    )


@app.post("/tasks/{task_id}/confirm")
async def respond_to_confirmation(task_id: str, response: ConfirmationResponse) -> Dict[str, Any]:
    """Respond to a tool confirmation request."""
    executor = get_agent_executor()

    success = await executor.respond_to_confirmation(task_id, response.call_id, response.response)

    if not success:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid confirmation response for task {task_id}",
        )

    return {"success": True, "task_id": task_id, "call_id": response.call_id}


# ============================================================================
# Command Execution Endpoints
# ============================================================================


@app.post("/executeCommand")
async def execute_command(
    request: ExecuteCommandRequest, http_request: Request
) -> StreamingResponse:
    """
    Execute a CLI command with SSE streaming.

    Executes the specified command and streams TaskStatusUpdateEvents
    as Server-Sent Events for real-time feedback.
    """
    from uuid import uuid4

    from joshu.a2a.commands.registry import get_command_registry
    from joshu.a2a.commands.types import CommandContext
    from joshu.commands.handlers import GitService

    registry = get_command_registry()
    command = registry.get(request.command)

    if not command:
        raise HTTPException(status_code=404, detail=f"Command not found: {request.command}")

    # Determine workspace path
    workspace_path = Path(
        request.workspace_path or os.environ.get("CODER_AGENT_WORKSPACE_PATH", ".")
    )

    # Create command context
    task_id = str(uuid4())
    ctx = CommandContext(
        workspace_path=workspace_path,
        config={},  # Could load from config file
        event_bus=get_event_bus(),
        executor=get_agent_executor(),
        git_service=GitService(project_root=workspace_path),
        task_id=task_id,
    )

    async def event_generator():
        """Generate SSE events from command execution."""
        try:
            # Publish start event
            start_event = AgentExecutionEvent.message(
                task_id,
                f"Executing command: {request.command}",
            )
            yield start_event.to_sse()

            # Execute command
            async for result in command.execute(ctx, request.args):
                # Check for client disconnect
                if await http_request.is_disconnected():
                    logger.info(f"Client disconnected during command: {request.command}")
                    break

                # Convert result to SSE event
                event = AgentExecutionEvent.message(
                    task_id,
                    result.message,
                )
                event.data["status"] = result.status.value
                event.data["command_data"] = result.data
                if result.error_message:
                    event.data["error"] = result.error_message
                yield event.to_sse()

            # Complete event
            complete_event = AgentExecutionEvent.complete(
                task_id,
                f"Command {request.command} completed",
            )
            yield complete_event.to_sse()

        except Exception as e:
            logger.error(f"Command execution error: {e}")
            error_event = AgentExecutionEvent.error(task_id, str(e))
            yield error_event.to_sse()

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/listCommands", response_model=List[CommandInfo])
async def list_commands() -> List[CommandInfo]:
    """
    List all available CLI commands.

    Returns a comprehensive list of all top-level commands,
    their descriptions, arguments, and subcommands.
    """
    from joshu.a2a.commands.registry import get_command_registry

    registry = get_command_registry()
    commands_data = registry.list_commands()

    result = []
    for cmd_data in commands_data:
        # Convert arguments
        arguments = [
            CommandArgumentInfo(
                name=arg["name"],
                description=arg["description"],
                type=arg.get("type", "string"),
                required=arg.get("required", False),
                default=arg.get("default"),
            )
            for arg in cmd_data.get("arguments", [])
        ]

        # Convert subcommands
        subcommands = [
            SubcommandInfo(
                name=sub["name"],
                description=sub["description"],
                arguments=[
                    CommandArgumentInfo(
                        name=arg["name"],
                        description=arg["description"],
                        type=arg.get("type", "string"),
                        required=arg.get("required", False),
                        default=arg.get("default"),
                    )
                    for arg in sub.get("arguments", [])
                ],
            )
            for sub in cmd_data.get("subcommands", [])
        ]

        result.append(
            CommandInfo(
                name=cmd_data["name"],
                description=cmd_data["description"],
                arguments=arguments,
                subcommands=subcommands,
            )
        )

    return result


# ============================================================================
# Agent Metadata Endpoints
# ============================================================================


@app.get("/.well-known/agent-card.json", response_model=AgentCard)
@app.get("/agent-card.json", response_model=AgentCard)
async def agent_card_route(request: Request) -> AgentCard:
    """The agent card, its url this server's JSON-RPC endpoint (POST /)."""
    return await agent_card(str(request.base_url))


async def agent_card(url: str = "") -> AgentCard:
    """
    Get agent metadata and capabilities.

    Returns information about the Joshu agent for client discovery.
    """
    from joshu.core.config import get_config_manager

    config = get_config_manager()
    provider = str(config.get("provider", "") or "").strip()
    model = str(config.get("model", "") or "").strip()
    if provider and model:
        configured = [model if model.startswith(f"{provider}/") else f"{provider}/{model}"]
    elif model:
        configured = [model]
    elif provider:
        configured = [provider]
    else:
        configured = []

    return AgentCard(
        name="Joshu",
        version=__version__,
        description="AI-powered CLI assistant with tool execution capabilities",
        url=url,
        capabilities={"streaming": True, "pushNotifications": False},
        skills=[
            AgentSkill(
                id="coding",
                name="Coding",
                description="Reads, writes and edits code in the server's workspace",
                tags=["code_generation", "code_editing", "file_operations"],
            ),
            AgentSkill(
                id="shell",
                name="Shell commands",
                description="Runs commands to build, test and inspect the project",
                tags=["shell_commands"],
            ),
            AgentSkill(
                id="research",
                name="Research",
                description="Searches the web and reads pages",
                tags=["web_search"],
            ),
        ],
        securitySchemes={"bearer": {"type": "http", "scheme": "bearer"}},
        security=[{"bearer": []}],
        supported_models=configured,
    )


# ============================================================================
# A2A JSON-RPC (message/send, message/stream, tasks/get, tasks/cancel and the
# 1.0 names); see joshu.a2a.jsonrpc
# ============================================================================


@app.post("/")
async def json_rpc(request: Request):
    from fastapi.responses import JSONResponse

    from joshu.a2a.jsonrpc import (
        INVALID_REQUEST,
        PARSE_ERROR,
        RpcError,
        error_body,
        get_handler,
        result_body,
        sse,
    )

    request_id: Any = None
    try:
        try:
            body = await request.json()
        except ValueError:
            raise RpcError(PARSE_ERROR, "Parse error")
        if not isinstance(body, dict) or body.get("jsonrpc") != "2.0":
            raise RpcError(INVALID_REQUEST, "Invalid request")
        request_id = body.get("id")
        params = body.get("params") or {}
        if not isinstance(params, dict):
            raise RpcError(INVALID_REQUEST, "params must be an object")
        handler = get_handler()
        operation, family = handler.method(body.get("method"))
        executor = get_agent_executor()
        if operation != "stream":
            result = await handler.call(executor, operation, family, params)
            return JSONResponse(result_body(request_id, result))

        stream = handler.stream(executor, family, params)
        # Errors in the request itself are a JSON-RPC error, not an empty stream
        first = await stream.__anext__()
    except RpcError as e:
        return JSONResponse(error_body(request_id, e))
    except Exception as e:
        logger.error(f"JSON-RPC request failed: {e}", exc_info=True)
        return JSONResponse(error_body(request_id, RpcError(-32603, "Internal error")))

    async def events():
        yield sse(result_body(request_id, first))
        try:
            async for item in stream:
                yield sse(result_body(request_id, item))
        except RpcError as e:
            yield sse(error_body(request_id, e))

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/health")
async def health_check() -> Dict[str, str]:
    """Health check endpoint."""
    return {"status": "healthy", "service": "joshu-a2a"}


# ============================================================================
# Server Runner
# ============================================================================


def run_server(host: str = "127.0.0.1", port: int = 8080) -> None:
    """
    Run the A2A server.

    Uses JOSHU_A2A_TOKEN as the bearer token, generating one if it isn't set.

    Args:
        host: Host to bind to
        port: Port to listen on
    """
    import secrets

    import uvicorn

    if not server_token():
        os.environ["JOSHU_A2A_TOKEN"] = secrets.token_urlsafe(24)
    logger.info(f"Starting A2A server on {host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Joshu A2A Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind to")
    parser.add_argument("--port", type=int, default=8080, help="Port to listen on")
    args = parser.parse_args()

    run_server(args.host, args.port)
