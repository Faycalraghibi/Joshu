"""Sub-agents, background tasks, worktree editing sub-agents, and agent teams."""

from __future__ import annotations

import contextvars
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Sequence

from joshu.core.costs import CostTracker
from joshu.core.llm_client import AssistantTurn, ChatClient, note_message
from joshu.core.permissions import PermissionManager, PermissionMode
from joshu.core.subagents import SubagentSpec
from joshu.core.system_prompt import build_subagent_prompt

if TYPE_CHECKING:
    from joshu.core.agent import Agent
    from joshu.core.agent_types import AgentHost as _AgentMixinBase
else:
    _AgentMixinBase = object

logger = logging.getLogger(__name__)

_UNSET: Any = object()

SUBAGENT_MAX_TURNS = 25
# Longest task_output(wait=true) waits for a background task
BACKGROUND_WAIT_SECONDS = 600

EDIT_SUBAGENT_NOTE = (
    "You are a sub-agent of Joshu doing one task in your own git worktree (a separate "
    "checkout of the project). Make the changes, check them (run the tests if there are "
    "any), and don't commit: your work is committed and applied for you when you finish. "
    "The main agent sees only your final message: say what you changed and how you "
    "checked it."
)

# Sub-agents every session has (besides those defined in .joshu/agents/)
BUILTIN_SUBAGENTS = {
    "research": "Read-only: searches and reads the project, answers with what it found",
    "editor": "Makes changes in its own git worktree; they're applied when it finishes",
}


@dataclass
class AgentResponse:
    text: str
    metadata: Dict[str, Any] = field(default_factory=dict)


class AgentEvents:
    """Callbacks the UI implements to show progress. All are no-ops by default."""

    def on_model_start(self) -> None:
        """A request to the model is about to be sent (show a working indicator)."""

    def on_text(self, delta: str) -> None:
        """Streamed model text."""

    def on_reasoning(self, delta: str) -> None:
        """Streamed reasoning, from models that show their thinking."""

    def on_turn_end(self, turn: AssistantTurn) -> None:
        """A model response finished (text and any tool calls are complete)."""

    def on_tool_start(self, name: str, arguments: Dict[str, Any]) -> None:
        """A tool is about to run (after permission was granted)."""

    def on_tool_end(self, name: str, output: str, success: bool) -> None:
        """A tool finished, failed, or was denied."""

    def on_compact(self, tokens_before: int, tokens_after: int) -> None:
        """Older turns were summarized to free context."""

    def on_context_cleared(self, items: int, tokens_freed: int) -> None:
        """Old tool results were replaced by short notes to free context."""

    def on_parallel_start(self, count: int) -> None:
        """Several read-only tools are about to run at the same time."""

    # Set by interfaces that can put questions to the user (the ask_user tool
    # is only offered when this is true)
    can_ask_user = False

    def ask_user(self, questions: List[Any]) -> Optional[List[Any]]:
        """
        Ask the user `questions` (joshu.core.ask.Question): one answer per
        question, a list of chosen labels or typed text (None = skipped), or
        None when the user dismissed them.
        """
        return None

    def show_plan(self, plan: str) -> None:
        """Show the plan the agent asks to carry out (exit_plan_mode), before the question."""


@dataclass
class BackgroundTask:
    """A sub-agent started with task(background=true)."""

    id: str
    description: str
    started: float = field(default_factory=time.monotonic)
    done: threading.Event = field(default_factory=threading.Event)
    result: Optional[str] = None
    delivered: bool = False  # its answer reached the model


def still_running_note(running: List["BackgroundTask"]) -> str:
    listing = ", ".join(f"{t.id} ({t.description})" for t in running)
    return (
        f"[Background tasks or teammates still running: {listing}] If your answer needs them, "
        "wait with task_output(task_id, wait=true) (a background task) or "
        "team_tasks(action='wait') (teammates); otherwise finish, and their answers come "
        "with the next message."
    )


def _max_subagent_depth(config: Any) -> int:
    """The subagent_depth setting (at least 1: the main agent can always delegate)."""
    try:
        return max(1, int(config.get("subagent_depth", 2)))
    except (TypeError, ValueError):
        return 2


class _SubagentEvents(AgentEvents):
    """Shows a sub-agent's tool calls through the parent's UI, labelled."""

    def __init__(self, parent: AgentEvents, label: str) -> None:
        self.parent = parent
        self.label = label

    def on_model_start(self) -> None:
        self.parent.on_model_start()

    def on_tool_start(self, name: str, arguments: Dict[str, Any]) -> None:
        self.parent.on_tool_start(f"{self.label} › {name}", arguments)

    def on_tool_end(self, name: str, output: str, success: bool) -> None:
        self.parent.on_tool_end(f"{self.label} › {name}", output, success)


class AgentDelegationMixin(_AgentMixinBase):
    """Sub-agent spawning, background tasks, git worktree edits, and teammate orchestration."""

    if TYPE_CHECKING:
        cost: CostTracker
        team_name: str

    def run_subagent(self, name: str, task: str) -> str:
        """
        Run a sub-agent the user picked (/subagent): `research` (read-only),
        `editor` (edits in its own worktree) or a defined one. Its answer is
        added to the conversation so the main agent knows what it did.
        """
        with self._state_lock:
            tool = self._local_tools.get("task")
        if tool is None:
            raise ValueError("sub-agents aren't available in this session")
        label = " ".join(task.split())[:40]
        if name == "editor":
            text = tool.function(description=label, prompt=task, edit=True)
        elif name == "research":
            text = tool.function(description=label, prompt=task)
        else:
            text = tool.function(description=label, prompt=task, agent=name)
        if not text.startswith("Error:"):
            self.messages.append(note_message(f"[I ran the {name} sub-agent on: {task}]"))
            self.messages.append(
                {"role": "assistant", "content": f"The {name} sub-agent answered:\n\n{text}"}
            )
            if self.persist:
                self._save()
        return text

    def _start_background_task(
        self, description: str, prompt: str, agent: Optional[str], edit: bool = False
    ) -> str:
        """
        Run a sub-agent on a thread; its answer is delivered later. A read-only
        one, or (edit) one that edits in its own worktree, applied when it ends.
        """
        record = BackgroundTask(id=uuid.uuid4().hex[:6], description=description)
        if edit:

            def edit_in_worktree() -> str:
                return self._run_editing_task(description, prompt, background=True)

            return self._run_in_background(record, edit_in_worktree)
        if agent:
            spec = self.subagents.get(agent)
            if spec is None:
                known = ", ".join(sorted(self.subagents)) or "none defined"
                return f"Error: unknown agent '{agent}' (available: {known})"
            if spec.remote:
                remote = spec

                def call_remote() -> str:
                    return remote.call_remote(prompt)

                return self._run_in_background(record, call_remote)
            if spec.tools is not None:
                return (
                    f"Error: '{agent}' has its own tools and may ask for approval: "
                    "run it without background"
                )
            sub_agent = self._make_defined_subagent(spec, description, quiet=True)
        else:
            sub_agent = self._make_subagent(
                PermissionManager(PermissionMode.PLAN, approver=None),
                description,
                max_turns=SUBAGENT_MAX_TURNS,
                quiet=True,
            )

        def run() -> str:
            try:
                return sub_agent.run(prompt).text or "(the sub-agent returned no answer)"
            finally:
                self._cleanup_subagent_hooks(sub_agent)
                self._add_usage(sub_agent.usage)
                with self._usage_lock:
                    self.cost.merge(sub_agent.cost)

        try:
            return self._run_in_background(record, run)
        except BaseException:
            self._cleanup_subagent_hooks(sub_agent)
            raise

    def _run_in_background(self, record: BackgroundTask, run: Callable[[], str]) -> str:
        """Start `run` on a thread as background task `record`."""
        with self._state_lock:
            self.background_tasks[record.id] = record
            self._local_tools["task_output"] = self._make_task_output_tool()
            self._loaded_tools.add("task_output")

        def work() -> None:
            try:
                text = run()
            except Exception as e:  # reported as its answer: nothing waits on the thread
                text = f"(the background task failed: {e})"
            record.result = text
            record.done.set()

        context = contextvars.copy_context()  # the workspace root follows the thread
        threading.Thread(
            target=context.run, args=(work,), name=f"joshu-task-{record.id}", daemon=True
        ).start()
        return (
            f"Started background task {record.id} ({record.description}). Go on with other work: "
            "its answer reaches you in a later message, or read it with "
            f'task_output(task_id="{record.id}", wait=true) when you need it.'
        )

    def background_running(self) -> List[Any]:
        """Background tasks (and, for the lead, teammates) still working."""
        with self._state_lock:
            tasks = list(self.background_tasks.values())
        running: List[Any] = [t for t in tasks if not t.done.is_set()]
        if self.team is not None and self.team_name == "lead":
            running += self.team.running()
        return running

    def _team_messages(self) -> List[str]:
        """Messages for this agent from its team (joshu.core.team), taken."""
        return self.team.take(self.team_name) if self.team is not None else []

    def _clone_background_permissions(self) -> PermissionManager:
        """Clone permissions for a background/teammate editing agent (no interactive approver)."""
        permissions = PermissionManager(
            self.permissions.mode,
            approver=None,
            sandbox=self.permissions.sandbox,
            sandboxed_shell=self.permissions.sandboxed_shell,
            rules=self.permissions.rules,
        )
        permissions.reviewer = self.permissions.reviewer  # auto mode still reviews
        return permissions

    def _run_in_worktree(
        self,
        label: str,
        prompt: str,
        build_agent: Callable[[Path], "Agent"],
        *,
        on_finally: Optional[Callable[["Agent"], None]] = None,
        on_response: Optional[Callable[[AgentResponse], None]] = None,
        on_outcome: Optional[Callable[[Any], None]] = None,
        empty_reply: Optional[str] = None,
        return_create_error: bool = False,
    ) -> str:
        """
        Run a sub-agent or editing teammate inside a fresh git worktree.

        Handles worktree creation, exception cleanup, usage/cost merging,
        checkpoint snapshotting before apply, `finish()`, and result formatting.
        """
        from joshu.core.worktrees import WorktreeError, create, finish, remove

        try:
            worktree = create(self.cwd, label)
        except WorktreeError as e:
            if return_create_error:
                return f"Error: {e}"
            raise

        try:
            sub_agent = build_agent(worktree.path)
        except BaseException:
            remove(worktree, delete_branch=True)
            raise

        try:
            response = sub_agent.run(prompt)
        except BaseException:
            remove(worktree, delete_branch=True)
            raise
        finally:
            if on_finally is not None:
                on_finally(sub_agent)
            self._add_usage(sub_agent.usage)
            with self._usage_lock:
                self.cost.merge(sub_agent.cost)

        if on_response is not None:
            on_response(response)

        def snapshot(paths: List[Path]) -> None:
            for path in paths:
                self.checkpoints.snapshot(path)

        try:
            outcome = finish(worktree, label, before_apply=snapshot)
        except WorktreeError as e:
            return f"{response.text}\n\n[Worktree] Error: {e}"

        if on_outcome is not None:
            on_outcome(outcome)

        body = response.text or empty_reply
        return "\n\n".join(
            part for part in (body, f"[Worktree] {outcome.message}", outcome.stat) if part
        )

    def _make_member_agent(self, member: Any, workspace: Optional[Path] = None) -> "Agent":
        """The Agent a teammate runs as (in `workspace` for an editing one)."""
        if member.edit:
            permissions = self._clone_background_permissions()
        else:
            permissions = PermissionManager(PermissionMode.PLAN, approver=None)
        agent = self._make_subagent(
            permissions,
            member.name,
            max_turns=self.max_turns if member.edit else SUBAGENT_MAX_TURNS,
            workspace=workspace,
            quiet=True,
        )
        agent.team, agent.team_name = self.team, member.name
        agent._local_tools["send_message"] = agent._make_send_message_tool()
        agent._local_tools["team_tasks"] = agent._make_team_tasks_tool()
        return agent

    def _run_member(self, member: Any, prompt: str) -> str:
        """One run of a teammate (on its thread); its answer goes to the lead."""
        if not member.edit:
            agent = member.agent
            before = dict(agent.usage)
            agent.cost = CostTracker()
            try:
                return agent.run(prompt).text or "(no answer)"
            finally:
                self._add_usage({k: agent.usage.get(k, 0) - before.get(k, 0) for k in agent.usage})
                with self._usage_lock:
                    self.cost.merge(agent.cost)

        def build_member(workspace: Path) -> "Agent":
            agent = self._make_member_agent(member, workspace=workspace)
            agent.messages += member.history  # its conversation goes on
            return agent

        def save_history(agent: "Agent") -> None:
            member.history = agent.messages[1:]

        return self._run_in_worktree(
            member.name,
            prompt,
            build_member,
            on_finally=save_history,
        )

    def _wait_for_team(self, timeout: int) -> str:
        """team_tasks(wait): until a message comes in (or, for the lead, all are idle)."""
        team = self.team
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with team.lock:
                waiting = (
                    team.lead_inbox
                    if self.team_name == "lead"
                    else (team.members[self.team_name].inbox)
                )
                if waiting:
                    break
            if self.team_name == "lead" and not team.running():
                break
            time.sleep(0.2)
        messages = self._team_messages()
        if messages:
            return "\n\n".join(messages)
        if self.team_name == "lead" and not team.running():
            return "Every teammate is idle and there are no new messages."
        return f"No message in {timeout}s.\n{team.describe()}"

    def _finished_background_tasks(self) -> List[str]:
        """Answers of background tasks that finished since last time, as notes for the model."""
        notes = []
        with self._state_lock:
            for record in list(self.background_tasks.values()):
                if record.done.is_set() and not record.delivered:
                    record.delivered = True
                    notes.append(
                        f"[Background task {record.id} ({record.description}) finished]\n"
                        f"{record.result}"
                    )
        return notes

    def _can_edit_in_worktrees(self) -> bool:
        if self.permissions.mode == PermissionMode.PLAN:
            return False
        from joshu.core.worktrees import repo_root

        return repo_root(self.cwd) is not None

    def _run_editing_task(self, description: str, prompt: str, background: bool = False) -> str:
        """
        A sub-agent that edits in its own worktree; its work is applied when it
        finishes. In the background it can't ask (nothing may prompt from its
        thread): what would need approval is refused, as in a headless run.
        """
        if self.permissions.mode == PermissionMode.PLAN:
            return "Error: plan mode is read-only, so sub-agents can't edit"
        from joshu.hooks.dispatcher import dispatch_subagent_stop

        permissions = self._clone_background_permissions() if background else self.permissions

        def build_editor(workspace: Path) -> "Agent":
            return self._make_subagent(
                permissions,
                description,
                max_turns=self.max_turns,
                workspace=workspace,
                quiet=background,
            )

        def on_outcome(outcome: Any) -> None:
            if outcome.applied and not background:
                self._changed_this_request = True

        return self._run_in_worktree(
            description,
            prompt,
            build_editor,
            on_response=lambda resp: dispatch_subagent_stop(
                self.session_id, description, resp.text
            ),
            on_outcome=on_outcome,
            empty_reply="(the sub-agent returned no answer)",
            return_create_error=True,
        )

    def _make_subagent(
        self,
        permissions: PermissionManager,
        label: str,
        max_turns: int,
        client: Optional[ChatClient] = None,
        tool_names: Optional[Sequence[str]] = None,
        system_prompt: Optional[str] = None,
        workspace: Optional[Path] = None,
        quiet: bool = False,
        session_id: Optional[str] = None,
    ) -> "Agent":
        same_cwd = workspace is None
        return self.__class__(
            client=client or self.client,
            permissions=permissions,
            # A background task shows nothing: the prompt may be on screen meanwhile
            events=AgentEvents() if quiet else _SubagentEvents(self.events, label),
            max_turns=min(self.max_turns, max_turns),
            max_tokens=self.max_tokens,
            temperature=self.temperature,
            context_window=self.context_window,
            tool_output_limit=self.tool_output_limit,
            tool_names=tool_names,
            system_prompt=system_prompt,
            cwd=workspace or self.cwd,
            session_id=session_id or f"{self.session_id}-sub",
            is_subagent=True,
            workspace=workspace,
            stream=False,
            depth=self.depth + 1,
            _repo_map_text=self._repo_map() if same_cwd else _UNSET,
            _subagents=self.subagents if same_cwd else None,
        )

    def _make_defined_subagent(
        self, spec: SubagentSpec, label: str, quiet: bool = False
    ) -> "Agent":
        """
        Sub-agent from a user definition.

        With a `tools` list it gets exactly those tools and shares this agent's
        permission gate (so edits and commands still need approval); without
        one it is read-only.
        """
        if spec.tools is None:
            permissions = PermissionManager(PermissionMode.PLAN, approver=None)
            tool_names = None
        else:
            permissions = self.permissions
            tool_names = list(spec.tools) + _server_tools(spec.mcp_servers)
        if spec.permission_mode is not None:
            mode = self._subagent_mode(spec)
            if mode != permissions.mode:
                permissions = PermissionManager(
                    mode,
                    approver=self.permissions.approver,
                    sandbox=self.permissions.sandbox,
                    sandboxed_shell=self.permissions.sandboxed_shell,
                    rules=self.permissions.rules,
                )
                permissions.reviewer = self.permissions.reviewer

        client = self.client
        if spec.model and spec.model != getattr(self.client, "model", None):
            from joshu.core import agent as agent_mod

            client = agent_mod.create_chat_client(spec.model)

        session_id = None
        if spec.hooks and spec.trusted():
            # Its own unique session id: the hooks fire for this agent run only
            session_id = f"{self.session_id}-sub-{spec.name}-{uuid.uuid4().hex[:6]}"
        elif spec.hooks:
            logger.warning(f"Agent {spec.name}: hooks ignored (the project isn't trusted)")

        sub_agent = self._make_subagent(
            permissions,
            f"{spec.name}: {label}",
            max_turns=spec.max_turns or SUBAGENT_MAX_TURNS,
            client=client,
            tool_names=tool_names,
            system_prompt=build_subagent_prompt(spec.system_prompt, self.cwd),
            quiet=quiet,
            session_id=session_id,
        )
        if session_id is not None:
            from joshu.hooks.dispatcher import get_hook_dispatcher

            for problem in get_hook_dispatcher().set_session_hooks(session_id, spec.hooks):
                logger.warning(f"Agent {spec.name}: {problem}")
            sub_agent._session_hooks_id = session_id
        return sub_agent

    @staticmethod
    def _cleanup_subagent_hooks(sub_agent: "Agent") -> None:
        """Remove per-subagent session hooks registered for `sub_agent`."""
        session_id = getattr(sub_agent, "_session_hooks_id", None)
        if not session_id:
            return
        from joshu.hooks.dispatcher import get_hook_dispatcher

        get_hook_dispatcher().set_session_hooks(session_id, {})
        sub_agent._session_hooks_id = None

    def _subagent_mode(self, spec: SubagentSpec) -> PermissionMode:
        """
        A definition's permission_mode: stricter than this agent's always
        applies; looser only from ~/.joshu/agents or a trusted project.
        """
        wanted = PermissionMode.from_string(spec.permission_mode or "default")
        current = self.permissions.mode
        if _LOOSENESS[wanted] <= _LOOSENESS[current]:
            return wanted
        if spec.source == "user" or (spec.source == "project" and spec.trusted()):
            return wanted
        logger.warning(
            f"Agent {spec.name}: permission_mode {wanted.value} ignored (looser than "
            f"{current.value}, from an untrusted definition)"
        )
        return current


# How much each mode lets run without asking
_LOOSENESS = {
    PermissionMode.PLAN: 0,
    PermissionMode.DEFAULT: 1,
    PermissionMode.ACCEPT_EDITS: 2,
    PermissionMode.AUTO: 3,
    PermissionMode.BYPASS: 4,
}


def _server_tools(servers: Sequence[str]) -> List[str]:
    """Names of the registered tools of these MCP servers."""
    if not servers:
        return []
    from joshu.core.tool_registry import ToolRegistry

    wanted = set(servers)
    names = []
    for spec in ToolRegistry().get_available_tools():
        definition = getattr(spec.function, "definition", None)
        if getattr(definition, "server_name", None) in wanted:
            names.append(spec.name)
    return names
