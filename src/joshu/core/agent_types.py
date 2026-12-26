"""Shared typing contract (`AgentHost`) for `Agent` mixins."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
)

if TYPE_CHECKING:
    from joshu.core.agent import Agent
    from joshu.core.agent_delegation import AgentEvents, BackgroundTask
    from joshu.core.checkpoints import CheckpointStore
    from joshu.core.costs import CostTracker
    from joshu.core.llm_client import ChatClient
    from joshu.core.permissions import PermissionManager, PermissionMode
    from joshu.core.skills import Skill
    from joshu.core.subagents import SubagentSpec
    from joshu.core.tool_executor import ToolExecutor
    from joshu.core.tool_registry import ToolRegistry, ToolSpec


class AgentHost:
    """Attributes and cross-mixin methods provided by `Agent` to its mixins."""

    # Core dependencies and configuration
    client: ChatClient
    permissions: PermissionManager
    events: AgentEvents
    max_turns: int
    max_tokens: int
    max_budget_usd: float
    max_request_tokens: int
    temperature: float
    context_window: int
    compact_threshold: float
    effort: Optional[str]
    tool_output_limit: int
    clear_tool_results_at: int
    cwd: Path
    session_id: str
    title: Optional[str]
    created_at: str
    persist: bool
    is_subagent: bool
    depth: int
    workspace: Optional[Path]
    stream: bool
    self_review: bool
    thinking: str
    retry_broken_replies: bool
    auto_memory: bool
    diagnostics_enabled: bool
    parallel_tools: bool
    last_verification: Optional[str]

    # Conversation, tools, and delegation state
    messages: List[Dict[str, Any]]
    usage: Dict[str, int]
    cost: CostTracker
    tool_call_count: int
    checkpoints: CheckpointStore
    shadow_snapshots: Dict[int, str]
    context_providers: List[Callable[[], Optional[str]]]
    subagents: Dict[str, SubagentSpec]
    skills: Dict[str, Skill]
    trace: List[Dict[str, Any]]
    background_tasks: Dict[str, BackgroundTask]
    team: Optional[Any]
    team_name: str

    # Internal locks, caches, and per-request flags
    _state_lock: threading.RLock
    _repo_map_lock: threading.Lock
    _usage_lock: threading.Lock
    _registry: ToolRegistry
    _formatter: ToolExecutor
    _tool_names: Optional[Set[str]]
    _local_tools: Dict[str, ToolSpec]
    _loaded_tools: Set[str]
    _defer_mode: Any
    _tools_cache_key: Optional[tuple]
    _tools_cache: Optional[List[Dict[str, Any]]]
    _initial_title: str
    _shadow: Any
    _shadow_off: bool
    _verify_off: bool
    _untested_edits: bool
    _ran_after_edit: bool
    _asked_self_check: bool
    _broken_edits: Dict[Path, int]
    _thinking_now: bool
    _changed_this_request: bool
    _repo_map_text: Optional[str]
    _system_prompt_override: Optional[str]
    _append_system_prompt: str
    _pricing: Dict[str, Any]
    _diagnostic_commands: Dict[str, str]
    _pending_notes: List[str]
    _think_hard: bool
    _request_text: str
    _auto_client: Optional[ChatClient]
    _auto_review_cache: Dict[tuple, Any]
    _last_call: Optional[tuple]
    _repeats: int
    _request_count: int
    _session_started: bool
    _denials: Dict[str, int]
    _usage_at_start: Dict[str, int]
    _session_hooks_id: Optional[str]
    _measured_context: Optional[Tuple[List[Dict[str, Any]], int, int]]

    # Cross-mixin methods
    def _shadow_repo(self) -> Any:
        """Return the project's shadow snapshot repo, or None."""
        raise NotImplementedError

    def _save(self) -> None:
        """Persist the current conversation."""
        raise NotImplementedError

    def _add_usage(self, usage: Dict[str, int]) -> None:
        """Add token usage counters under the usage lock."""
        raise NotImplementedError

    def _add_cost(self, usage: Dict[str, int]) -> None:
        """Add token usage and estimated USD cost."""
        raise NotImplementedError

    def _trace_event(self, kind: str, name: str, seconds: float, **details: Any) -> None:
        """Record a trace entry."""
        raise NotImplementedError

    def _repo_map(self) -> Optional[str]:
        """Return the cached repository map for this conversation."""
        raise NotImplementedError

    def _display_path(self, path: Path) -> Path:
        """Return a path relative to cwd when possible."""
        raise NotImplementedError

    def set_mode(self, mode: PermissionMode) -> None:
        """Switch permission mode and refresh the system prompt."""
        raise NotImplementedError

    def refresh_system_prompt(self) -> None:
        """Rebuild the system prompt in-place."""
        raise NotImplementedError

    def tool_specs(self) -> List[ToolSpec]:
        """Return active tool specs offered to the model."""
        raise NotImplementedError

    def deferred_tools(self, specs: Optional[List[ToolSpec]] = None) -> List[ToolSpec]:
        """Return deferred tools not yet loaded."""
        raise NotImplementedError

    def _load_tools_spec(self) -> ToolSpec:
        """Build the `load_tools` tool specification."""
        raise NotImplementedError

    def _make_task_output_tool(self) -> ToolSpec:
        """Build the `task_output` tool specification."""
        raise NotImplementedError

    def _make_send_message_tool(self) -> ToolSpec:
        """Build the `send_message` tool specification."""
        raise NotImplementedError

    def _make_team_tasks_tool(self) -> ToolSpec:
        """Build the `team_tasks` tool specification."""
        raise NotImplementedError

    def _can_edit_in_worktrees(self) -> bool:
        """Return whether editing sub-agents/teammates can run in worktrees."""
        raise NotImplementedError

    def _start_background_task(
        self, description: str, prompt: str, agent: Optional[str], edit: bool = False
    ) -> str:
        """Start a sub-agent in a background thread."""
        raise NotImplementedError

    def _run_editing_task(self, description: str, prompt: str, background: bool = False) -> str:
        """Run an editing sub-agent inside its own git worktree."""
        raise NotImplementedError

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
    ) -> Agent:
        """Instantiate a sub-agent inheriting this agent's settings."""
        raise NotImplementedError

    def _make_defined_subagent(self, spec: SubagentSpec, label: str, quiet: bool = False) -> Agent:
        """Instantiate a sub-agent from a user/project SubagentSpec."""
        raise NotImplementedError

    @staticmethod
    def _cleanup_subagent_hooks(sub_agent: Agent) -> None:
        """Remove session-scoped hooks attached to a sub-agent."""
        raise NotImplementedError

    def _run_member(self, member: Any, prompt: str) -> str:
        """Execute one turn/run of a teammate."""
        raise NotImplementedError

    def _make_member_agent(self, member: Any, workspace: Optional[Path] = None) -> Agent:
        """Instantiate the Agent backing a teammate."""
        raise NotImplementedError

    def _wait_for_team(self, timeout: int) -> str:
        """Wait for a team message or for all teammates to become idle."""
        raise NotImplementedError
