"""Phase 5 regression tests for A2A cleanup, checkpoint restore, and handlers naming."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest

from joshu.a2a.event_bus import ExecutionEventBus
from joshu.a2a.executor import MAX_RETAINED_TASKS, AgentExecutor
from joshu.a2a.task import AgentSettings, Task, TaskState
from joshu.a2a.task_store import InMemoryTaskStore
from joshu.commands.handlers import perform_init
from joshu.commands.types import NoOpActionReturn, SubmitPromptActionReturn
from joshu.core.chat_session import (
    ChatMessage,
    ChatSession,
    ChatSessionConfig,
    MessageRole,
)
from joshu.core.llm_client import AssistantTurn


class _StaticClient:
    model = "fake"

    def __init__(self, reply: str = "ok") -> None:
        self._reply = reply

    def complete(self, messages, tools=None, *, on_text=None, **kwargs):
        if on_text:
            on_text(self._reply)
        return AssistantTurn(content=self._reply)


def test_agent_executor_removed_dead_tool_methods():
    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
    )
    assert not hasattr(executor, "_process_tool_calls")
    assert not hasattr(executor, "_request_confirmation")
    assert not hasattr(executor, "_execute_tool_call")
    assert not hasattr(executor, "_tool_executor")
    assert MAX_RETAINED_TASKS == 500


def test_agent_executor_prunes_oldest_terminal_tasks_and_sequence_counters(tmp_path):
    store = InMemoryTaskStore()
    executor = AgentExecutor(
        task_store=store,
        event_bus=ExecutionEventBus(),
        client_factory=lambda _settings: _StaticClient("done"),
        max_retained_tasks=3,
    )

    async def drive():
        settings = AgentSettings(target_directory=str(tmp_path), approval_mode="plan")
        task_ids = []
        for idx in range(5):
            task = await executor.create_task(f"task {idx}", settings)
            task_ids.append(task.task_id)
            async for _event in executor.execute_task(task.task_id):
                pass
        return task_ids

    task_ids = asyncio.run(drive())

    retained = executor.list_active_tasks()
    assert len(retained) == 3
    assert retained == task_ids[2:]
    assert set(executor._sequence_counters.keys()) == set(retained)

    # Evicted task can still be reconstructed from the TaskStore
    reloaded = asyncio.run(executor.get_task(task_ids[0]))
    assert reloaded.task_id == task_ids[0]
    assert reloaded.state == TaskState.COMPLETED
    assert reloaded.session.history.messages[0].role == MessageRole.USER
    # Reloading does not exceed max_retained_tasks
    assert len(executor.list_active_tasks()) == 3
    assert task_ids[0] in executor.list_active_tasks()


def test_agent_executor_never_prunes_non_terminal_tasks(tmp_path):
    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
        max_retained_tasks=2,
    )

    async def drive():
        settings = AgentSettings(target_directory=str(tmp_path))
        active_task = await executor.create_task("still running", settings)
        active_task.start()

        finished_1 = await executor.create_task("done 1", settings)
        finished_1.start()
        finished_1.complete()

        finished_2 = await executor.create_task("done 2", settings)
        finished_2.start()
        finished_2.complete()

        newest = await executor.create_task("newest", settings)
        return active_task.task_id, finished_1.task_id, finished_2.task_id, newest.task_id

    active_id, fin1_id, fin2_id, newest_id = asyncio.run(drive())
    retained = executor.list_active_tasks()

    assert active_id in retained
    assert newest_id in retained
    assert fin1_id not in retained
    assert fin2_id not in retained
    assert len(retained) == 2


def test_agent_executor_cancel_prunes_excess_terminal_tasks(tmp_path):
    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
        max_retained_tasks=2,
    )

    async def drive():
        settings = AgentSettings(target_directory=str(tmp_path))
        t1 = await executor.create_task("t1", settings)
        t2 = await executor.create_task("t2", settings)
        t3 = await executor.create_task("t3", settings)
        # All 3 are non-terminal, so none pruned yet
        assert len(executor.list_active_tasks()) == 3

        ok = await executor.cancel_task(t1.task_id, "stop")
        assert ok is True
        return t1.task_id, t2.task_id, t3.task_id

    t1_id, t2_id, t3_id = asyncio.run(drive())
    retained = executor.list_active_tasks()
    assert retained == [t2_id, t3_id]
    assert t1_id not in executor._sequence_counters


def test_server_tasks_metadata_uses_public_list_active_tasks(monkeypatch):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from joshu.a2a import server

    # Verify server.py does not touch private executor._active_tasks
    server_source = inspect.getsource(server)
    assert "._active_tasks" not in server_source
    assert "executor.list_active_tasks()" in server_source

    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
    )
    list_calls: list[int] = []
    orig_list = executor.list_active_tasks

    def spy_list():
        result = orig_list()
        list_calls.append(len(result))
        return result

    monkeypatch.setattr(executor, "list_active_tasks", spy_list)
    monkeypatch.setattr(server, "get_agent_executor", lambda: executor)
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "p5-token")

    task = asyncio.run(executor.create_task("check metadata", AgentSettings()))
    client = TestClient(server.app)
    resp = client.get("/tasks/metadata", headers={"Authorization": "Bearer p5-token"})

    assert resp.status_code == 200
    payload = resp.json()
    assert len(payload) == 1
    assert payload[0]["task_id"] == task.task_id
    assert list_calls == [1]


def test_chat_session_restore_checkpoint_preserves_tool_metadata():
    session = ChatSession(
        ChatSessionConfig(model="gpt-4o", system_prompt="System prompt."),
    )
    session.start()
    session.add_user_message("Search for Joshu")
    tool_calls = [
        {
            "id": "call_abc",
            "type": "function",
            "function": {"name": "web_search", "arguments": '{"query": "Joshu"}'},
        }
    ]
    session.add_assistant_message("Searching...", tool_calls=tool_calls)
    session.add_tool_result("Search result payload", tool_call_id="call_abc", name="web_search")

    before_api = session.get_messages_for_api()
    session.create_checkpoint("after_tool")

    # Mutate history after checkpoint
    session.add_user_message("Follow-up")
    session.add_assistant_message("Extra reply")
    assert len(session.history) == 6

    assert session.restore_checkpoint("after_tool") is True
    assert len(session.history) == 4
    assert session.get_messages_for_api() == before_api

    restored_tool_msg = session.history.messages[-1]
    assert restored_tool_msg.role == MessageRole.TOOL
    assert restored_tool_msg.name == "web_search"
    assert restored_tool_msg.tool_call_id == "call_abc"
    assert restored_tool_msg.content == "Search result payload"

    restored_assistant_msg = session.history.messages[-2]
    assert restored_assistant_msg.tool_calls == tool_calls


def test_task_from_dict_preserves_message_roles_and_tool_fields():
    task = Task.create(AgentSettings(model="test"), task_id="task-roundtrip")
    task.session.history.add(ChatMessage.user("run search"))
    task.session.history.add(
        ChatMessage.assistant(
            "",
            tool_calls=[{"id": "call_1", "type": "function", "function": {"name": "read_file"}}],
        )
    )
    task.session.history.add(ChatMessage.tool("file text", tool_call_id="call_1", name="read_file"))

    restored = Task.from_dict(task.to_dict())
    assert [m.role for m in restored.session.history.messages] == [
        MessageRole.USER,
        MessageRole.ASSISTANT,
        MessageRole.TOOL,
    ]
    tool_msg = restored.session.history.messages[-1]
    assert tool_msg.name == "read_file"
    assert tool_msg.tool_call_id == "call_1"
    # Second serialization succeeds because roles are MessageRole enums
    assert (
        restored.to_dict()["session_state"]["history"] == task.to_dict()["session_state"]["history"]
    )


def test_perform_init_uses_agents_md_naming(tmp_path: Path):
    import joshu.commands.handlers as handlers

    sig = inspect.signature(perform_init)
    params = list(sig.parameters.keys())
    assert params[0] == "project_dir"
    assert params[1] == "does_agents_md_exist"
    assert "gemini_path" not in inspect.getsource(handlers)

    noop = perform_init(tmp_path, does_agents_md_exist=True)
    assert isinstance(noop, NoOpActionReturn)
    assert noop.metadata["path"] == str(tmp_path / "AGENTS.md")

    submit = perform_init(tmp_path, does_agents_md_exist=False)
    assert isinstance(submit, SubmitPromptActionReturn)
    assert submit.metadata["target_file"] == str(tmp_path / "AGENTS.md")
    assert "AGENTS.md" in submit.prompt
