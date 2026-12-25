"""Regression tests for Phase 0 Core Agent, SDK, Permissions, Sandbox, and Hooks fixes."""

from __future__ import annotations

import ast
import atexit
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_agent_loop import FakeClient, call, make_agent, text

from joshu.core import verify, worktrees
from joshu.core.agent import Agent
from joshu.core.config import get_config_manager
from joshu.core.llm_client import AssistantTurn, ToolCall
from joshu.core.permissions import (
    PermissionManager,
    PermissionMode,
    PermissionRule,
    PermissionRules,
)
from joshu.core.sandbox import BubblewrapSandbox
from joshu.core.sessions import joshu_home
from joshu.hooks import schemas as hook_schemas
from joshu.hooks.dispatcher import get_hook_dispatcher
from joshu.hooks.events import HookEvent
from joshu.sdk import Session, _events_class
from joshu.tools import filesystem_tools


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


@pytest.fixture
def workspace(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    get_hook_dispatcher().clear()
    yield tmp_path
    get_hook_dispatcher().clear()
    filesystem_tools._workspace_root = None


# --------------------------------------------------------------- 1. worktrees


def test_worktree_commit_and_finish_preserve_filenames_with_spaces(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "init.txt").write_text("init\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")

    wt = worktrees.create(repo, "spaces")
    try:
        (wt.path / "my spaced file.txt").write_text("hello\n", encoding="utf-8")
        sub = wt.path / "dir with space"
        sub.mkdir()
        (sub / "sub file.py").write_text("X = 1\n", encoding="utf-8")

        changed = worktrees.commit(wt, "add spaced files")
        assert sorted(changed) == ["dir with space/sub file.py", "my spaced file.txt"]
    finally:
        worktrees.remove(wt, delete_branch=True)

    wt2 = worktrees.create(repo, "spaces apply")
    (wt2.path / "another spaced file.txt").write_text("applied\n", encoding="utf-8")
    outcome = worktrees.finish(wt2, "apply spaced file")
    assert outcome.applied is True
    assert outcome.files == ["another spaced file.txt"]
    assert (repo / "another spaced file.txt").read_text(encoding="utf-8") == "applied\n"


# ------------------------------------------------------- 2. agent_conversation


def test_agent_reset_clears_title_counts_dynamic_tools_and_cache(workspace):
    agent = make_agent(FakeClient([text("ok")]), cwd=workspace)
    agent.title = "Custom Title"
    agent._initial_title = "First prompt"
    agent.tool_call_count = 7
    agent._local_tools["task_output"] = agent._make_task_output_tool()
    agent._local_tools["send_message"] = agent._make_send_message_tool()
    agent._local_tools["team_tasks"] = agent._make_team_tasks_tool()
    agent._loaded_tools.update({"task_output", "send_message", "team_tasks", "web_fetch"})
    # Populate tools cache before reset
    assert agent.request_tools()
    assert agent._tools_cache is not None
    assert agent._tools_cache_key is not None

    agent.reset()

    assert agent.title is None
    assert agent._initial_title == ""
    assert agent.tool_call_count == 0
    assert "task_output" not in agent._local_tools
    assert "send_message" not in agent._local_tools
    assert "team_tasks" not in agent._local_tools
    assert "task" in agent._local_tools  # static local tools remain
    assert agent._loaded_tools == set()
    assert agent._tools_cache is None
    assert agent._tools_cache_key is None


def test_agent_conversation_has_no_redundant_local_datetime_imports():
    import joshu.core.agent_conversation as mod

    tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
    local_datetime_imports = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for child in ast.walk(node):
                if isinstance(child, ast.ImportFrom) and child.module == "datetime":
                    local_datetime_imports.append((node.name, child.lineno))
    assert local_datetime_imports == []


# ----------------------------------------------------------- 3. agent_tools


def test_request_tools_cache_invalidates_when_edit_format_changes(workspace):
    cfg = get_config_manager()
    old = cfg.get("edit_format", "auto")
    try:
        cfg.set("edit_format", "replace")
        agent = make_agent(FakeClient([]), cwd=workspace)
        names_before = {t["function"]["name"] for t in agent.request_tools()}
        assert "apply_patch" not in names_before

        cfg.set("edit_format", "patch")
        names_after = {t["function"]["name"] for t in agent.request_tools()}
        assert "apply_patch" in names_after

        cfg.set("edit_format", "replace")
        names_again = {t["function"]["name"] for t in agent.request_tools()}
        assert "apply_patch" not in names_again
    finally:
        cfg.set("edit_format", old)


# ----------------------------------------- 4. parallel safety & concurrency


def test_parallel_safe_excludes_background_task(workspace):
    agent = make_agent(FakeClient([]), cwd=workspace)
    assert agent._parallel_safe(ToolCall("1", "task", '{"description": "d", "prompt": "p"}'))
    assert agent._parallel_safe(
        ToolCall("2", "task", '{"description": "d", "prompt": "p", "edit": true}')
    )
    assert not agent._parallel_safe(
        ToolCall("3", "task", '{"description": "d", "prompt": "p", "background": true}')
    )
    assert not agent._parallel_safe(
        ToolCall(
            "4", "task", '{"description": "d", "prompt": "p", "edit": true, "background": true}'
        )
    )


def test_lazy_repo_map_builds_once_under_concurrency(workspace, monkeypatch):
    build_calls = []

    def slow_build(cwd, mode):
        build_calls.append((cwd, mode))
        time.sleep(0.05)
        return "MAP"

    monkeypatch.setattr("joshu.core.repo_map.build_repo_map", slow_build)
    agent = make_agent(FakeClient([]), cwd=workspace)
    if hasattr(agent, "_repo_map_text"):
        delattr(agent, "_repo_map_text")

    barrier = threading.Barrier(6)
    results = []

    def worker():
        barrier.wait()
        results.append(agent._repo_map())

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results == ["MAP"] * 6
    assert len(build_calls) == 1


def test_subagent_session_hooks_cleaned_up_on_success_and_error(workspace):
    script = workspace / "noop.py"
    script.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    agent_def = joshu_home() / "agents" / "hooked_p0.md"
    agent_def.parent.mkdir(parents=True, exist_ok=True)
    agent_def.write_text(
        "---\n"
        "description: Hooked\n"
        "tools: read_file\n"
        "hooks:\n"
        "  before_tool:\n"
        f'    - command: \'"{sys.executable}" "{script}"\'\n'
        "---\n"
        "Read files.\n",
        encoding="utf-8",
    )
    (workspace / "a.txt").write_text("alpha", encoding="utf-8")

    # 1. Normal completion cleans up session hooks
    client = FakeClient(
        [
            call("task", description="read", prompt="read a.txt", agent="hooked_p0"),
            call("read_file", call_id="s1", path="a.txt"),
            text("sub done"),
            text("done"),
        ]
    )
    agent = Agent(client=client, system_prompt="main", cwd=workspace)
    agent.run("go")

    dispatcher = get_hook_dispatcher()
    remaining = [
        h for h in dispatcher._hooks.get(HookEvent.BEFORE_TOOL, []) if h.session_id is not None
    ]
    assert remaining == []

    # 2. Failure during sub_agent.run also cleans up session hooks
    class CrashSubClient:
        model = "fake"

        def __init__(self):
            self.calls = 0

        def complete(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return call("task", description="read", prompt="read a.txt", agent="hooked_p0")
            if self.calls == 2:
                raise RuntimeError("subagent boom")
            return text("handled")

    agent2 = Agent(client=CrashSubClient(), system_prompt="main", cwd=workspace)
    agent2.run("go")
    remaining_after_error = [
        h for h in dispatcher._hooks.get(HookEvent.BEFORE_TOOL, []) if h.session_id is not None
    ]
    assert remaining_after_error == []


def test_background_defined_subagent_cleans_up_session_hooks(workspace):
    script = workspace / "noop_bg.py"
    script.write_text("import sys\nsys.stdin.read()\n", encoding="utf-8")
    agent_def = joshu_home() / "agents" / "hooked_bg.md"
    agent_def.parent.mkdir(parents=True, exist_ok=True)
    agent_def.write_text(
        "---\n"
        "description: Hooked BG\n"
        "hooks:\n"
        "  before_tool:\n"
        f'    - command: \'"{sys.executable}" "{script}"\'\n'
        "---\n"
        "Read files.\n",
        encoding="utf-8",
    )

    class BgRouter:
        model = "fake"

        def complete(self, messages, tools=None, **kwargs):
            if "Read files." in str(messages[0]["content"]):
                return AssistantTurn(content="bg sub done", finish_reason="stop")
            return AssistantTurn(content="main done", finish_reason="stop")

    agent = Agent(client=BgRouter(), system_prompt="main", cwd=workspace)
    task_tool = agent._local_tools["task"]
    out = task_tool.function(description="bg", prompt="check", agent="hooked_bg", background=True)
    assert "Started background task" in out

    deadline = time.monotonic() + 5
    while agent.background_running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not agent.background_running()

    dispatcher = get_hook_dispatcher()
    remaining = [
        h for h in dispatcher._hooks.get(HookEvent.BEFORE_TOOL, []) if h.session_id is not None
    ]
    assert remaining == []


# ----------------------------------------------------------------- 5. sdk


def test_sdk_events_class_is_cached_and_handlers_locked(workspace):
    cls1 = _events_class()
    cls2 = _events_class()
    assert cls1 is cls2

    s1 = Session(cwd=workspace, client=FakeClient([text("a")]))
    s2 = Session(cwd=workspace, client=FakeClient([text("b")]))
    assert s1.agent.events.__class__ is cls1
    assert s2.agent.events.__class__ is cls1
    assert hasattr(s1, "_handlers_lock")


# --------------------------------------------------------- 6. permissions


@pytest.mark.parametrize(
    "tool_name, path, pattern, expected",
    [
        ("multi_edit", "src/app.py", "src/*.py", True),
        ("multi_edit", r"src\nested\app.py", "src/*.py", True),
        ("multi_edit", "tests/app.py", "src/*.py", False),
        ("notebook_edit", "notebooks/demo.ipynb", "notebooks/*.ipynb", True),
        ("notebook_edit", r"notebooks\demo.ipynb", "notebooks/*.ipynb", True),
        ("notebook_edit", "src/demo.ipynb", "notebooks/*.ipynb", False),
    ],
)
def test_permission_rule_matches_multi_edit_and_notebook_edit(tool_name, path, pattern, expected):
    rule = PermissionRule.parse(f"{tool_name}({pattern})")
    assert rule.matches(tool_name, {"path": path}) is expected


def test_permission_rules_deny_multi_edit_and_notebook_edit():
    rules = PermissionRules.from_config(
        {"deny": ["multi_edit(secret/*)", "notebook_edit(private/*.ipynb)"]}
    )
    pm = PermissionManager(PermissionMode.ACCEPT_EDITS, rules=rules)
    assert not pm.check("multi_edit", {"path": r"secret\a.py"}, requires_approval=True).allowed
    assert not pm.check(
        "notebook_edit", {"path": r"private\n.ipynb"}, requires_approval=True
    ).allowed
    assert pm.check("multi_edit", {"path": r"src\a.py"}, requires_approval=True).allowed


# ------------------------------------------------------------- 7. sandbox


def test_sandbox_close_stops_proxy_and_manages_atexit(tmp_path, monkeypatch):
    registered = []
    unregistered = []
    real_register = atexit.register
    real_unregister = atexit.unregister

    def track_register(fn, *args, **kwargs):
        registered.append(fn)
        return real_register(fn, *args, **kwargs)

    def track_unregister(fn):
        unregistered.append(fn)
        return real_unregister(fn)

    monkeypatch.setattr(atexit, "register", track_register)
    monkeypatch.setattr(atexit, "unregister", track_unregister)

    sandbox = BubblewrapSandbox(tmp_path, allowed_domains=["github.com"], hide=[])
    proxy = sandbox.proxy()
    assert proxy is not None
    assert proxy.running is True
    assert len(registered) == 1

    sandbox.close()
    assert proxy.running is False
    assert sandbox._proxy is None
    assert unregistered == registered

    # Idempotent second close
    sandbox.close()
    assert sandbox._proxy is None


# ---------------------------------------------------- 8 & 9. dead code gone


def test_dead_verify_max_rounds_removed():
    assert not hasattr(verify, "MAX_ROUNDS")


def test_dead_hook_data_classes_removed():
    for name in (
        "SessionStartData",
        "BeforeAgentData",
        "BeforeToolSelectionData",
        "BeforeToolData",
        "AfterToolData",
        "AfterAgentData",
        "SessionEndData",
    ):
        assert not hasattr(hook_schemas, name)
    # Active schemas remain intact
    assert hasattr(hook_schemas, "HookPayload")
    assert hasattr(hook_schemas, "HookResponse")
    assert hasattr(hook_schemas, "HookResult")
