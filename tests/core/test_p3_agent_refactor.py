"""Phase 3 tests: worktrees/jobs boundary, shared worktree delegation, Agent._run() decomposition, and AgentHost typing."""

from __future__ import annotations

import ast
import inspect
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_agent_loop import FakeClient, call, make_agent, text, tool_messages

from joshu.core import agent as agent_mod
from joshu.core import (
    agent_conversation,
    agent_delegation,
    agent_pipeline,
    agent_tools,
    agent_types,
    jobs,
    worktrees,
)
from joshu.core.agent import (
    BUILTIN_SUBAGENTS,
    DENIALS_STOP,
    LOOP_STOP,
    SELF_REVIEW_NOTE,
    Agent,
    AgentEvents,
    AgentResponse,
    _RequestLoopState,
    create_chat_client,
)
from joshu.core.config import get_config_manager
from joshu.core.llm_client import AssistantTurn
from joshu.core.permissions import (
    ApprovalChoice,
    PermissionManager,
    PermissionMode,
    PermissionRules,
)
from joshu.core.team import Member
from joshu.hooks.dispatcher import get_hook_dispatcher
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
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.py").write_text("A = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    filesystem_tools.set_workspace_root(root)
    get_hook_dispatcher().clear()
    monkeypatch.chdir(root)
    yield root
    get_hook_dispatcher().clear()
    filesystem_tools._workspace_root = None


@pytest.fixture
def workspace(tmp_path: Path):
    filesystem_tools.set_workspace_root(tmp_path)
    get_hook_dispatcher().clear()
    yield tmp_path
    get_hook_dispatcher().clear()
    filesystem_tools._workspace_root = None


# ---------------------------------------------- 1. worktrees / jobs boundary


def test_worktrees_public_diff_stat_and_delete_branch(repo: Path):
    wt = worktrees.create(repo, "pub-api")
    try:
        (wt.path / "a.py").write_text("A = 2\n", encoding="utf-8")
        changed = worktrees.commit(wt, "update a.py")
        assert changed == ["a.py"]

        # Default base (HEAD) and explicit base both report the diff stat
        stat_default = worktrees.diff_stat(repo, wt.branch)
        stat_explicit = worktrees.diff_stat(repo, wt.branch, wt.base)
        assert "a.py" in stat_default
        assert stat_default == stat_explicit
    finally:
        worktrees.remove(wt, delete_branch=False)

    assert wt.branch in _git(repo, "branch")
    worktrees.delete_branch(repo, wt.branch)
    assert wt.branch not in _git(repo, "branch")
    # Deleting an already-gone branch is a safe no-op
    worktrees.delete_branch(repo, wt.branch)


def test_jobs_module_does_not_import_private_worktrees_git():
    source = Path(jobs.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    private_imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "joshu.core.worktrees":
            for alias in node.names:
                if alias.name.startswith("_"):
                    private_imports.append(alias.name)
        elif isinstance(node, ast.Attribute) and node.attr == "_git":
            private_imports.append("_git")
    assert private_imports == []


def test_jobs_run_and_apply_use_public_worktree_helpers(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    calls: list[tuple[str, str]] = []
    real_diff_stat = worktrees.diff_stat
    real_delete_branch = worktrees.delete_branch

    def spy_diff_stat(cwd: Path, branch: str, base=None) -> str:
        calls.append(("diff_stat", branch))
        return real_diff_stat(cwd, branch, base)

    def spy_delete_branch(cwd: Path, branch: str) -> None:
        calls.append(("delete_branch", branch))
        real_delete_branch(cwd, branch)

    monkeypatch.setattr(worktrees, "diff_stat", spy_diff_stat)
    monkeypatch.setattr(worktrees, "delete_branch", spy_delete_branch)

    job = jobs.start("bump A", repo, permission_mode="accept_edits", spawn=False)
    finished = jobs.run(
        job.id,
        client=FakeClient(
            [
                call("replace", path="a.py", old_string="A = 1", new_string="A = 9"),
                text("done"),
            ]
        ),
    )
    assert finished.status == jobs.DONE
    assert "a.py" in finished.stat
    assert ("diff_stat", job.branch) in calls

    applied = jobs.apply(job.id)
    assert applied.applied is True
    assert ("delete_branch", job.branch) in calls
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 9\n"


# ------------------------------------ 2. shared worktree execution / cloning


def test_clone_background_permissions_strips_approver_and_keeps_policy(workspace: Path):
    rules = PermissionRules.from_config({"deny": ["write_file(secret/*)"]})
    reviewer = object()
    approver = lambda req: ApprovalChoice.YES  # noqa: E731
    pm = PermissionManager(
        PermissionMode.ACCEPT_EDITS,
        approver=approver,
        sandbox=object(),
        sandboxed_shell=True,
        rules=rules,
    )
    pm.reviewer = reviewer
    agent = Agent(client=FakeClient([]), permissions=pm, system_prompt="sys", cwd=workspace)

    cloned = agent._clone_background_permissions()
    assert cloned is not pm
    assert cloned.mode == PermissionMode.ACCEPT_EDITS
    assert cloned.approver is None
    assert cloned.sandbox is pm.sandbox
    assert cloned.sandboxed_shell is True
    assert cloned.rules is rules
    assert cloned.reviewer is reviewer


def test_shared_worktree_runner_cleans_up_on_run_and_build_errors(repo: Path):
    agent = make_agent(FakeClient([]), mode=PermissionMode.BYPASS, cwd=repo)

    # 1. Error during build_agent cleans up the worktree and branch
    def failing_build(_workspace: Path):
        raise RuntimeError("build boom")

    with pytest.raises(RuntimeError, match="build boom"):
        agent._run_in_worktree("build-fail", "go", failing_build)
    assert "joshu/" not in _git(repo, "branch")
    assert list(worktrees.worktrees_dir().glob("*")) == []

    # 2. Error during sub_agent.run cleans up the worktree and branch and still merges usage
    class BoomClient:
        model = "fake"

        def complete(self, messages, tools=None, **kwargs):
            raise RuntimeError("run boom")

    def build_boom_agent(ws: Path):
        sub = agent._make_subagent(
            agent.permissions,
            "run-fail",
            max_turns=2,
            client=BoomClient(),
            workspace=ws,
            quiet=True,
        )
        sub.usage["prompt_tokens"] = 17
        return sub

    with pytest.raises(RuntimeError, match="run boom"):
        agent._run_in_worktree("run-fail", "go", build_boom_agent)
    assert agent.usage["prompt_tokens"] == 17
    assert "joshu/" not in _git(repo, "branch")
    assert list(worktrees.worktrees_dir().glob("*")) == []


def test_shared_worktree_runner_handles_create_and_finish_errors(
    repo: Path, monkeypatch: pytest.MonkeyPatch
):
    agent = make_agent(FakeClient([]), mode=PermissionMode.BYPASS, cwd=repo)

    # create error: return_create_error=True returns string, False raises
    def fail_create(cwd: Path, label: str):
        raise worktrees.WorktreeError("cannot create")

    monkeypatch.setattr(worktrees, "create", fail_create)
    assert agent._run_editing_task("desc", "prompt") == "Error: cannot create"
    with pytest.raises(worktrees.WorktreeError, match="cannot create"):
        agent._run_in_worktree("desc", "prompt", lambda ws: agent, return_create_error=False)

    # finish error returns sub-agent response text with [Worktree] Error note
    monkeypatch.undo()
    monkeypatch.setattr(
        worktrees,
        "finish",
        lambda wt, msg, before_apply=None: (_ for _ in ()).throw(
            worktrees.WorktreeError("finish failed")
        ),
    )
    sub_client = FakeClient([text("sub answer")])
    agent2 = make_agent(sub_client, mode=PermissionMode.BYPASS, cwd=repo)
    out = agent2._run_editing_task("fin-err", "do work")
    assert "sub answer" in out and "[Worktree] Error: finish failed" in out
    # Clean up the worktree left because finish was stubbed
    for p in list(worktrees.worktrees_dir().glob("*")):
        _git(repo, "worktree", "remove", "--force", str(p))
    for line in _git(repo, "branch").splitlines():
        name = line.strip().lstrip("* ")
        if name.startswith("joshu/"):
            worktrees.delete_branch(repo, name)


def test_editing_teammate_and_subagent_both_merge_usage_and_preserve_history(repo: Path):
    class UsageClient:
        model = "fake"

        def __init__(self, turns):
            self.turns = list(turns)

        def complete(self, messages, tools=None, **kwargs):
            turn = self.turns.pop(0)
            turn.usage = {"prompt_tokens": 10, "completion_tokens": 5, "cached_tokens": 0}
            return turn

    # Editing teammate via _run_member
    teammate_client = UsageClient(
        [
            call("replace", path="a.py", old_string="A = 1", new_string="A = 3"),
            text("teammate done"),
        ]
    )
    lead = make_agent(teammate_client, mode=PermissionMode.ACCEPT_EDITS, cwd=repo)
    lead.team = SimpleNamespace(take=lambda _: [], running=lambda: [])
    member = Member(name="dev", description="codes", edit=True)
    result = lead._run_member(member, "update A to 3")
    assert "teammate done" in result
    assert "Applied to the working tree" in result
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 3\n"
    assert lead.usage["prompt_tokens"] == 20
    assert lead.usage["completion_tokens"] == 10
    assert len(member.history) >= 3  # user + assistant tool call + tool result + final reply

    # Editing sub-agent via _run_editing_task
    sub_client = UsageClient(
        [
            call("replace", path="a.py", old_string="A = 3", new_string="A = 4"),
            text("editor done"),
        ]
    )
    lead2 = make_agent(sub_client, mode=PermissionMode.ACCEPT_EDITS, cwd=repo)
    out = lead2._run_editing_task("edit-a", "update A to 4")
    assert "editor done" in out and "Applied to the working tree" in out
    assert lead2._changed_this_request is True
    assert lead2.usage["prompt_tokens"] == 20
    assert (repo / "a.py").read_text(encoding="utf-8") == "A = 4\n"


# ----------------------------------------- 3. Agent._run() decomposed edges


def test_agent_run_max_turns_stop(workspace: Path):
    (workspace / "x.txt").write_text("hi\n", encoding="utf-8")
    client = FakeClient(
        [
            call("read_file", call_id="c1", path="x.txt"),
            call("read_file", call_id="c2", path="x.txt"),
        ]
    )
    agent = make_agent(client, cwd=workspace, max_turns=2)
    resp = agent.run("read twice")
    assert resp.metadata["stopped"] == "max_turns"
    assert resp.metadata["turns"] == 2
    assert "Stopped after 2 turns" in resp.text


def test_agent_run_budget_and_token_limit_stop(workspace: Path):
    # Token budget stop
    client = FakeClient(
        [
            AssistantTurn(
                tool_calls=[call("list_directory", path=".").tool_calls[0]],
                usage={"prompt_tokens": 60, "completion_tokens": 50},
            ),
            text("never reached"),
        ]
    )
    agent = make_agent(client, cwd=workspace, max_request_tokens=100)
    resp = agent.run("list")
    assert resp.metadata["stopped"] == "budget"
    assert "max_request_tokens" in resp.text
    assert len(client.requests) == 1

    # USD budget stop before first call when cost is already at limit
    agent2 = make_agent(FakeClient([text("never")]), cwd=workspace, max_budget_usd=0.01)
    agent2.cost.add(0.02)
    resp2 = agent2.run("hi")
    assert resp2.metadata["stopped"] == "budget"
    assert "budget" in resp2.text


def test_agent_run_loop_stop(workspace: Path):
    (workspace / "x.txt").write_text("same\n", encoding="utf-8")
    turns = [call("read_file", call_id=f"c{i}", path="x.txt") for i in range(LOOP_STOP + 1)]
    agent = make_agent(FakeClient(turns), cwd=workspace, max_turns=20)
    resp = agent.run("keep reading")
    assert resp.metadata["stopped"] == "loop"
    assert f"{LOOP_STOP} times in a row" in resp.text


def test_agent_run_denial_stop(workspace: Path):
    # In DEFAULT mode with no approver, write_file is denied every time
    turns = [
        call("write_file", call_id=f"w{i}", path=f"f{i}.txt", content="x")
        for i in range(DENIALS_STOP + 1)
    ]
    agent = make_agent(FakeClient(turns), mode=PermissionMode.DEFAULT, cwd=workspace, max_turns=20)
    resp = agent.run("write files")
    assert resp.metadata["stopped"] == "denied"
    assert "kept being denied" in resp.text


def test_agent_run_self_review_prompts_once_after_change(workspace: Path):
    cfg = get_config_manager()
    old_verify = cfg.get("verify_command", "")
    old_review = cfg.get("self_review", True)
    try:
        cfg.set("verify_command", "off")
        cfg.set("self_review", True)
        client = FakeClient(
            [
                call("write_file", path="hello.txt", content="world\n"),
                text("Wrote hello.txt."),
                text("Reviewed and confirmed hello.txt is written."),
            ]
        )
        agent = make_agent(client, mode=PermissionMode.ACCEPT_EDITS, cwd=workspace)
        resp = agent.run("create hello.txt")
        assert resp.text == "Reviewed and confirmed hello.txt is written."
        assert resp.metadata["turns"] == 3
        notes = [m["content"] for m in agent.messages if m.get("role") == "user"]
        assert any(SELF_REVIEW_NOTE in str(n) for n in notes)
    finally:
        cfg.set("verify_command", old_verify)
        cfg.set("self_review", old_review)


def test_agent_run_verification_retries_on_failure_and_skips_self_review_when_passed(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = get_config_manager()
    old_review = cfg.get("self_review", True)
    try:
        cfg.set("self_review", True)
        verify_calls = 0

        def fake_verify(self: Agent):
            nonlocal verify_calls
            verify_calls += 1
            if verify_calls == 1:
                self.last_verification = "failed"
                self._untested_edits = True
                return "[Tests failed] fix bug"
            self.last_verification = "passed"
            self._untested_edits = False
            return None

        client = FakeClient(
            [
                call("write_file", path="mod.py", content="X = 1\n"),
                text("First try done."),
                call(
                    "replace", call_id="c2", path="mod.py", old_string="X = 1", new_string="X = 2"
                ),
                text("Fixed and verified."),
            ]
        )
        agent = make_agent(client, mode=PermissionMode.ACCEPT_EDITS, cwd=workspace)
        monkeypatch.setattr(agent, "_verify", lambda: fake_verify(agent))
        resp = agent.run("write mod.py")
        assert resp.text == "Fixed and verified."
        assert verify_calls == 2
        assert resp.metadata["verification"] == "passed"
        # Verification passed -> self_review note should NOT have been injected
        assert not any(
            SELF_REVIEW_NOTE in str(m.get("content"))
            for m in agent.messages
            if m.get("role") == "user"
        )
    finally:
        cfg.set("self_review", old_review)


def test_agent_run_length_continuation_increases_max_tokens(workspace: Path):
    seen_limits: list[int] = []

    class LengthClient:
        model = "fake"

        def __init__(self):
            self.turns = [
                AssistantTurn(content="partial", finish_reason="length"),
                AssistantTurn(content="complete answer", finish_reason="stop"),
            ]

        def complete(self, messages, tools=None, *, max_tokens=4096, **kwargs):
            seen_limits.append(max_tokens)
            return self.turns.pop(0)

    agent = make_agent(LengthClient(), cwd=workspace, max_tokens=1024)
    resp = agent.run("explain")
    assert resp.text == "complete answer"
    assert seen_limits == [1024, 2048]


def test_agent_run_helpers_and_loop_state_structure():
    state = _RequestLoopState(tool_calls_before=3, max_tokens=4096)
    assert state.tool_calls_before == 3
    assert state.max_tokens == 4096
    assert state.stop_continues == 0
    assert state.verify_rounds == 0
    assert state.reviewed is False
    assert state.length_continues == 0
    assert state.malformed_retries == 0
    assert state.told_still_running is False
    for helper in (
        "_dispatch_request_hooks",
        "_prepare_request_messages",
        "_run_model_turn",
        "_handle_final_reply",
        "_check_post_tool_stops",
    ):
        assert callable(getattr(Agent, helper))


# ------------------------------------ 4. AgentHost typing & re-export guards


def test_mixins_use_agent_host_instead_of_getattr_boilerplate():
    assert hasattr(agent_types, "AgentHost")
    for mod in (agent_conversation, agent_delegation, agent_pipeline, agent_tools):
        source = inspect.getsource(mod)
        assert "def __getattr__" not in source, f"{mod.__name__} still defines __getattr__"


def test_agent_module_reexports_preserved():
    assert agent_mod.Agent is Agent
    assert agent_mod.AgentEvents is AgentEvents
    assert agent_mod.AgentResponse is AgentResponse
    assert agent_mod.BUILTIN_SUBAGENTS is BUILTIN_SUBAGENTS
    assert agent_mod.create_chat_client is create_chat_client
    assert callable(agent_mod.truncate_output)
    assert callable(agent_mod.malformed_reply)
    assert callable(agent_mod.still_running_note)
    assert callable(agent_mod.still_broken_note)
    assert tool_messages is not None
