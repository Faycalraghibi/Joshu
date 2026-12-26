"""
The A2A protocol's JSON-RPC binding, on top of the same executor as the REST routes.

Both method families are accepted, and each is answered in its own shapes:

- A2A 0.3: message/send, message/stream, tasks/get, tasks/cancel
  (objects carry a `kind`; states are lowercase, e.g. "input-required")
- A2A 1.0: SendMessage, SendStreamingMessage, GetTask, CancelTask
  (results wrap `task` / `statusUpdate` / `artifactUpdate`; states are
  TASK_STATE_*)

A task that needs an approval stops in input-required, its status message
naming the tool call. The client answers with another message carrying the
task's id: "yes" (once), "always" (for the session), "no" (skip this call)
or "stop" (cancel the task), as text or as a data part {"decision": ...}.

NOTE: transport only, like server.py: no new agent logic.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from joshu.a2a.events import AgentExecutionEvent, EventType
from joshu.a2a.executor import AgentExecutor, TaskNotFoundError
from joshu.a2a.task import AgentSettings, TaskState

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = "0.3.0"

METHODS: Dict[str, Tuple[str, str]] = {
    "message/send": ("send", "0.3"),
    "message/stream": ("stream", "0.3"),
    "tasks/get": ("get", "0.3"),
    "tasks/cancel": ("cancel", "0.3"),
    "SendMessage": ("send", "1.0"),
    "SendStreamingMessage": ("stream", "1.0"),
    "GetTask": ("get", "1.0"),
    "CancelTask": ("cancel", "1.0"),
}

# JSON-RPC and A2A error codes
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
TASK_NOT_FOUND = -32001
TASK_NOT_CANCELABLE = -32002
UNSUPPORTED_OPERATION = -32004

DECISIONS = {
    "yes": "proceed_once",
    "y": "proceed_once",
    "approve": "proceed_once",
    "proceed": "proceed_once",
    "proceed_once": "proceed_once",
    "always": "proceed_session",
    "proceed_session": "proceed_session",
    "no": "cancel",
    "n": "cancel",
    "deny": "cancel",
    "cancel": "cancel",
    "stop": "cancel_task",
    "cancel_task": "cancel_task",
}

TERMINAL = {TaskState.COMPLETED.value, TaskState.FAILED.value, TaskState.CANCELED.value}
MAX_RUNS = 200
MAX_RUN_EVENTS = 1000
# Events after which a stream ends (the task finished or waits for an answer)
FINAL_EVENTS = {EventType.CONFIRMATION_REQUEST, EventType.COMPLETE, EventType.ERROR}


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Run:
    """One task's execution, consumed in the background so requests can come and go."""

    def __init__(self, executor: AgentExecutor, task_id: str, context_id: str) -> None:
        self.executor = executor
        self.task_id = task_id
        self.context_id = context_id
        self.events: List[AgentExecutionEvent] = []
        self._event_offset = 0
        self._subscribers = 0
        self.state = TaskState.SUBMITTED.value
        self.result = ""
        self.error = ""
        self.pending: Optional[Dict[str, Any]] = None  # the confirmation awaiting an answer
        self.done = False
        self._signal = asyncio.Event()
        self._job: Optional[asyncio.Task] = None

    @property
    def event_offset(self) -> int:
        return self._event_offset

    @property
    def event_count(self) -> int:
        return self._event_offset + len(self.events)

    def add_subscriber(self) -> None:
        self._subscribers += 1

    def remove_subscriber(self) -> None:
        if self._subscribers > 0:
            self._subscribers -= 1
        self._prune_events()

    def _prune_events(self) -> None:
        if self.done and self._subscribers == 0 and self.events:
            self._event_offset += len(self.events)
            self.events.clear()

    def start(self) -> None:
        self._job = asyncio.ensure_future(self._consume())

    async def _consume(self) -> None:
        try:
            async for event in self.executor.execute_task(self.task_id):
                self._record(event)
        except Exception as e:  # execute_task reports its own failures as events
            logger.error(f"A2A run {self.task_id} failed: {e}")
            self.error = self.error or str(e)
            self.state = TaskState.FAILED.value
        finally:
            if self.state not in TERMINAL:
                try:
                    task = await self.executor.get_task(self.task_id)
                    self.state = task.state.value
                except TaskNotFoundError:
                    self.state = TaskState.FAILED.value
                if self.state not in TERMINAL:
                    self.state = TaskState.CANCELED.value
            self.pending = None
            self.done = True
            self._prune_events()
            self._wake()

    def _record(self, event: AgentExecutionEvent) -> None:
        kind = event.event_type
        if kind == EventType.STATE_CHANGE and "new_state" in event.data:
            self.state = event.data["new_state"]
        elif kind == EventType.CONFIRMATION_REQUEST:
            self.state = TaskState.INPUT_REQUIRED.value
            self.pending = dict(event.data)
        elif kind == EventType.MESSAGE:
            self.result = str(event.data.get("content") or "")
        elif kind == EventType.COMPLETE:
            self.state = TaskState.COMPLETED.value
            self.result = str(event.data.get("result") or self.result)
        elif kind == EventType.ERROR:
            self.state = TaskState.FAILED.value
            self.error = str(event.data.get("error") or "")
        self.events.append(event)
        if len(self.events) > MAX_RUN_EVENTS:
            overflow = len(self.events) - MAX_RUN_EVENTS
            del self.events[:overflow]
            self._event_offset += overflow
        self._wake()

    def _wake(self) -> None:
        self._signal.set()
        self._signal = asyncio.Event()

    @property
    def paused(self) -> bool:
        return self.done or self.state == TaskState.INPUT_REQUIRED.value

    async def wait_for_change(self) -> None:
        await self._signal.wait()

    async def answer(self, decision: str) -> None:
        if self.pending is None:
            raise RpcError(UNSUPPORTED_OPERATION, "The task is not waiting for an answer")
        call_id = self.pending["call_id"]
        self.pending = None
        self.state = TaskState.WORKING.value
        if not await self.executor.respond_to_confirmation(self.task_id, call_id, decision):
            raise RpcError(INVALID_PARAMS, "The answer was not accepted")
        self._wake()

    async def until_paused(self) -> None:
        while not self.paused:
            await self.wait_for_change()


class JsonRpcHandler:
    """Turns JSON-RPC requests into executor calls; one per server process."""

    def __init__(self) -> None:
        self.runs: "OrderedDict[str, Run]" = OrderedDict()

    # ------------------------------------------------------------------ shapes

    @staticmethod
    def _state(state: str, family: str) -> str:
        if family == "0.3":
            return state
        return "TASK_STATE_" + state.upper().replace("-", "_")

    @staticmethod
    def _text_part(text: str, family: str) -> Dict[str, Any]:
        return {"kind": "text", "text": text} if family == "0.3" else {"text": text}

    @staticmethod
    def _data_part(data: Dict[str, Any], family: str) -> Dict[str, Any]:
        return {"kind": "data", "data": data} if family == "0.3" else {"data": data}

    def _agent_message(self, run: Run, parts: List[Dict[str, Any]], family: str) -> Dict[str, Any]:
        message: Dict[str, Any] = {
            "messageId": str(uuid.uuid4()),
            "role": "agent" if family == "0.3" else "ROLE_AGENT",
            "parts": parts,
            "taskId": run.task_id,
            "contextId": run.context_id,
        }
        if family == "0.3":
            message["kind"] = "message"
        return message

    def _status(self, run: Run, family: str, note: str = "") -> Dict[str, Any]:
        # A progress note is from while the task worked, however far it has got since
        state = TaskState.WORKING.value if note else run.state
        status: Dict[str, Any] = {"state": self._state(state, family), "timestamp": _now()}
        parts: List[Dict[str, Any]] = []
        if note:
            parts = [self._text_part(note, family)]
        elif state == TaskState.INPUT_REQUIRED.value and run.pending:
            pending = run.pending
            parts = [
                self._text_part(
                    f"Approve {pending.get('tool_name')}? {pending.get('description') or ''}".strip()
                    + " Reply yes, always, no or stop.",
                    family,
                ),
                self._data_part(
                    {
                        "call_id": pending.get("call_id"),
                        "tool_name": pending.get("tool_name"),
                        "arguments": pending.get("arguments"),
                        "decisions": ["yes", "always", "no", "stop"],
                    },
                    family,
                ),
            ]
        elif state == TaskState.FAILED.value and run.error:
            parts = [self._text_part(run.error, family)]
        if parts:
            status["message"] = self._agent_message(run, parts, family)
        return status

    def _artifact(self, run: Run, family: str) -> Dict[str, Any]:
        return {
            "artifactId": f"{run.task_id}-result",
            "name": "result",
            "parts": [self._text_part(run.result, family)],
        }

    def _task(self, run: Run, family: str) -> Dict[str, Any]:
        task: Dict[str, Any] = {
            "id": run.task_id,
            "contextId": run.context_id,
            "status": self._status(run, family),
        }
        if run.result:
            task["artifacts"] = [self._artifact(run, family)]
        if family == "0.3":
            task["kind"] = "task"
        return task

    def _status_update(self, run: Run, family: str, note: str = "") -> Dict[str, Any]:
        update: Dict[str, Any] = {
            "taskId": run.task_id,
            "contextId": run.context_id,
            "status": self._status(run, family, note),
        }
        if family == "0.3":
            update.update(kind="status-update", final=not note and run.paused)
            return update
        return {"statusUpdate": update}

    def _artifact_update(self, run: Run, family: str) -> Dict[str, Any]:
        update: Dict[str, Any] = {
            "taskId": run.task_id,
            "contextId": run.context_id,
            "artifact": self._artifact(run, family),
        }
        if family == "0.3":
            update.update(kind="artifact-update", lastChunk=True)
            return update
        return {"artifactUpdate": update}

    def _wrap_task(self, run: Run, family: str) -> Dict[str, Any]:
        task = self._task(run, family)
        return task if family == "0.3" else {"task": task}

    # ------------------------------------------------------------------ input

    @staticmethod
    def _message(params: Dict[str, Any]) -> Dict[str, Any]:
        message = params.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("parts"), list):
            raise RpcError(INVALID_PARAMS, "params.message with parts is required")
        return message

    @staticmethod
    def _text_of(message: Dict[str, Any]) -> str:
        return "\n".join(
            str(part["text"])
            for part in message["parts"]
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ).strip()

    @staticmethod
    def _decision_of(message: Dict[str, Any], text: str) -> Optional[str]:
        for part in message["parts"]:
            data = part.get("data") if isinstance(part, dict) else None
            if isinstance(data, dict) and isinstance(data.get("decision"), str):
                return DECISIONS.get(data["decision"].strip().lower())
        return DECISIONS.get(text.strip().lower().rstrip(".!"))

    @staticmethod
    def _settings(params: Dict[str, Any], message: Dict[str, Any]) -> AgentSettings:
        metadata: Dict[str, Any] = {}
        for source in (message.get("metadata"), params.get("metadata")):
            if isinstance(source, dict):
                metadata.update(source.get("joshu", source))
        return AgentSettings(
            model=str(metadata.get("model") or "default"),
            target_directory=str(metadata.get("target_directory") or "."),
            approval_mode=str(metadata.get("approval_mode") or "safe_only"),
        )

    @staticmethod
    def _task_id(params: Dict[str, Any]) -> str:
        task_id = params.get("id") or params.get("name") or ""
        task_id = str(task_id).rsplit("/", 1)[-1]  # 1.0 resource names: tasks/{id}
        if not task_id:
            raise RpcError(INVALID_PARAMS, "params.id is required")
        return task_id

    @staticmethod
    def _blocking(params: Dict[str, Any]) -> bool:
        configuration = params.get("configuration") or {}
        if configuration.get("returnImmediately") is True:
            return False
        return configuration.get("blocking", True) is not False

    # ------------------------------------------------------------------ runs

    def _keep(self, run: Run) -> None:
        self.runs[run.task_id] = run
        self.runs.move_to_end(run.task_id)
        if len(self.runs) > MAX_RUNS:
            for tid in list(self.runs):
                if len(self.runs) <= MAX_RUNS:
                    break
                if tid != run.task_id and self.runs[tid].done:
                    self.runs.pop(tid, None)

    async def _start_or_answer(self, executor: AgentExecutor, params: Dict[str, Any]) -> Run:
        message = self._message(params)
        text = self._text_of(message)
        task_id = message.get("taskId")
        if task_id:
            run = self.runs.get(str(task_id))
            if run is None:
                raise RpcError(TASK_NOT_FOUND, "Task not found", {"taskId": task_id})
            if run.done:
                raise RpcError(UNSUPPORTED_OPERATION, "The task has ended; start a new one")
            decision = self._decision_of(message, text)
            if decision is None:
                raise RpcError(INVALID_PARAMS, "Answer the approval with yes, always, no or stop")
            await run.answer(decision)
            return run
        if not text:
            raise RpcError(INVALID_PARAMS, "The message has no text")
        task = await executor.create_task(text, self._settings(params, message))
        run = Run(executor, task.task_id, str(message.get("contextId") or task.task_id))
        self._keep(run)
        run.start()
        return run

    async def _run_for(self, executor: AgentExecutor, task_id: str) -> Run:
        run = self.runs.get(task_id)
        if run is not None:
            return run
        try:  # created through the REST routes, or before a restart
            task = await executor.get_task(task_id)
        except TaskNotFoundError:
            raise RpcError(TASK_NOT_FOUND, "Task not found", {"taskId": task_id})
        run = Run(executor, task_id, task_id)
        run.state = task.state.value
        run.done = task.is_terminal
        return run

    # ------------------------------------------------------------------ methods

    def method(self, name: Any) -> Tuple[str, str]:
        if not isinstance(name, str) or name not in METHODS:
            raise RpcError(METHOD_NOT_FOUND, f"Method not found: {name}")
        return METHODS[name]

    async def call(
        self, executor: AgentExecutor, operation: str, family: str, params: Dict[str, Any]
    ) -> Dict[str, Any]:
        if operation == "send":
            run = await self._start_or_answer(executor, params)
            if self._blocking(params):
                await run.until_paused()
            return self._wrap_task(run, family)
        if operation == "get":
            return self._task(await self._run_for(executor, self._task_id(params)), family)
        if operation == "cancel":
            task_id = self._task_id(params)
            run = await self._run_for(executor, task_id)
            if not await executor.cancel_task(task_id, "Canceled by the A2A client"):
                raise RpcError(TASK_NOT_CANCELABLE, "The task has already ended")
            if run.task_id in self.runs:
                await asyncio.wait_for(self._until_done(run), timeout=10)
            else:
                run.state, run.done = TaskState.CANCELED.value, True
            return self._task(run, family)
        raise RpcError(METHOD_NOT_FOUND, "Use message/stream over SSE")

    @staticmethod
    async def _until_done(run: Run) -> None:
        while not run.done:
            await run.wait_for_change()

    async def stream(
        self, executor: AgentExecutor, family: str, params: Dict[str, Any]
    ) -> AsyncIterator[Dict[str, Any]]:
        """Stream results: the task, then status and artifact updates until it pauses."""
        run = await self._start_or_answer(executor, params)
        run.add_subscriber()
        try:
            seen = run.event_count  # only what happens from here on
            yield self._wrap_task(run, family)
            ended = False
            while True:
                while seen < run.event_count:
                    if seen < run.event_offset:
                        seen = run.event_offset
                    if seen >= run.event_count:
                        break
                    event = run.events[seen - run.event_offset]
                    seen += 1
                    update = self._update_for(run, event, family)
                    if update is not None:
                        ended = event.event_type in FINAL_EVENTS or (
                            event.event_type == EventType.STATE_CHANGE
                            and event.data.get("new_state") in TERMINAL
                        )
                        yield update
                if run.paused and seen >= run.event_count:
                    if not ended:  # e.g. canceled without a last event
                        yield self._status_update(run, family)
                    break
                await run.wait_for_change()
        finally:
            run.remove_subscriber()

    def _update_for(
        self, run: Run, event: AgentExecutionEvent, family: str
    ) -> Optional[Dict[str, Any]]:
        kind = event.event_type
        data = event.data
        if kind == EventType.MESSAGE:
            return self._artifact_update(run, family)
        if kind == EventType.TOOL_CALL and data.get("status") == "executing":
            return self._status_update(run, family, f"Running {data.get('tool_name')}")
        if kind == EventType.THOUGHT:
            return self._status_update(run, family, str(data.get("content") or ""))
        if kind in FINAL_EVENTS:
            return self._status_update(run, family)
        if kind == EventType.STATE_CHANGE and data.get("new_state") in TERMINAL:
            return self._status_update(run, family)
        return None


def error_body(request_id: Any, error: RpcError) -> Dict[str, Any]:
    body: Dict[str, Any] = {"code": error.code, "message": error.message}
    if error.data is not None:
        body["data"] = error.data
    return {"jsonrpc": "2.0", "id": request_id, "error": body}


def result_body(request_id: Any, result: Any) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def sse(body: Dict[str, Any]) -> str:
    return f"data: {json.dumps(body)}\n\n"


_handler: Optional[JsonRpcHandler] = None


def get_handler() -> JsonRpcHandler:
    global _handler
    if _handler is None:
        _handler = JsonRpcHandler()
    return _handler
