"""Shared state touched from several threads stays consistent."""

import threading
import time
from types import SimpleNamespace

from joshu.core.checkpoints import CheckpointStore
from joshu.core.llm_client import AssistantTurn, FallbackChatClient, LLMError
from joshu.tools import filesystem_tools

# ---------------------------------------------------------------- checkpoints


def test_snapshots_from_many_threads_are_all_kept(tmp_path):
    store = CheckpointStore()
    store.begin("request", 1)
    paths = []
    for i in range(200):
        path = tmp_path / f"f{i}.txt"
        path.write_text(str(i), encoding="utf-8")
        paths.append(path)

    threads = [
        threading.Thread(target=lambda chunk=paths[i::8]: [store.snapshot(p) for p in chunk])
        for i in range(8)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(store.checkpoints) == 1
    assert len(store.checkpoints[0].files) == 200


def test_checkpoint_store_has_a_lock():
    assert hasattr(CheckpointStore(), "_lock")


# ------------------------------------------------------------ fallback client


class Down:
    model = "down"

    def complete(self, messages, tools=None, **kwargs):
        time.sleep(0.001)
        raise LLMError("unavailable", unavailable=True)


class Up:
    model = "up"

    def complete(self, messages, tools=None, **kwargs):
        return AssistantTurn(content="ok")


def test_fallback_reorders_safely_from_many_threads():
    client = FallbackChatClient([Down(), Up()])
    errors = []

    def call():
        try:
            client.complete([{"role": "user", "content": "hi"}])
        except Exception as e:  # pragma: no cover - the failure being tested
            errors.append(e)

    threads = [threading.Thread(target=call) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert sorted(c.model for c in client.clients) == ["down", "up"]


# ---------------------------------------------------- A2A workspace per task


def test_a2a_task_does_not_change_the_process_workspace(tmp_path, monkeypatch):
    from joshu.a2a import agent_runner
    from joshu.a2a.task import AgentSettings

    seen = []

    class Client:
        model = "fake"

        def complete(self, messages, tools=None, **kwargs):
            seen.append(filesystem_tools.get_workspace_root())
            return AssistantTurn(content="done", finish_reason="stop")

    monkeypatch.setattr("joshu.mcp.startup.load_mcp_tools", lambda *a, **k: 0)
    filesystem_tools._workspace_root = None
    target = tmp_path / "target"
    target.mkdir()
    settings = AgentSettings(target_directory=str(target), approval_mode="default")
    runner = agent_runner.AgentTaskRunner("hi", settings, client_factory=lambda s: Client())
    runner._run_agent()

    assert seen and seen[0] == target.resolve()  # the task works in its directory
    assert filesystem_tools._workspace_root is None  # the process's stays as it was


# ----------------------------------------------------------- SDK stream cancel


def test_closing_a_stream_early_does_not_wait_for_the_request(monkeypatch, tmp_path):
    from joshu import sdk

    finished = threading.Event()

    class Slow:
        model = "fake"

        def complete(self, messages, tools=None, *, on_text=None, **kwargs):
            if on_text:
                on_text("first ")
            for _ in range(100):
                time.sleep(0.05)
                if on_text:
                    on_text(".")
            finished.set()
            return AssistantTurn(content="done", finish_reason="stop")

    session = sdk.Session(cwd=tmp_path, client=Slow(), load_mcp=False, stream_text=True)
    stream = session.stream("hi")
    next(stream)
    started = time.monotonic()
    stream.close()

    assert time.monotonic() - started < 2
    assert not finished.is_set()


# --------------------------------------------------------- MCP task references


def test_mcp_registry_keeps_its_background_tasks():
    from joshu.mcp import registry

    assert hasattr(registry, "_background_tasks")


def test_auto_mode_review_reports_its_usage():
    from joshu.core.auto_mode import review_action

    class Reviewer:
        def complete(self, messages, **kwargs):
            return SimpleNamespace(
                content='{"decision": "allow", "reason": "ok"}',
                usage={"prompt_tokens": 50, "completion_tokens": 5},
            )

    seen = []
    review_action(
        Reviewer(), "run tests", "run_shell_command", {"command": "pytest"}, on_usage=seen.append
    )
    assert seen == [{"prompt_tokens": 50, "completion_tokens": 5}]
