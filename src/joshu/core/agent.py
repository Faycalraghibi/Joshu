"""
The agent loop.

Assemble context → call the model with tools → run each requested tool through
the permission gate and hooks → feed results back → repeat until the model
answers without calling a tool (or the turn limit is reached).
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from joshu.core.agent_conversation import (  # noqa: F401
    AFTER_FAILURE_NOTE,
    ANNOUNCED_STEP,
    ANNOUNCED_STEP_NOTE,
    CUT_OFF_NOTE,
    EMPTY_REPLY_NOTE,
    EXPLORE_TOOLS,
    LENGTH_NOTE,
    MAX_LENGTH_CONTINUES,
    MAX_MALFORMED_RETRIES,
    MAX_OUTPUT_TOKENS,
    MAX_STOP_CONTINUES,
    MAX_TRACE,
    MAX_VERIFY_ROUNDS,
    SELF_CHECK_NOTE,
    SELF_REVIEW_NOTE,
    SIDE_QUESTION_NOTE,
    THINK_HARD,
    TOOL_AS_TEXT_NOTE,
    TOOL_MARKUP,
    AgentConversationMixin,
    Rewind,
    _answerable,
    _only_announces,
    _tool_failed,
    _without_code_blocks,
    looks_cut_off,
    malformed_reply,
)
from joshu.core.agent_delegation import (  # noqa: F401
    _UNSET,
    BACKGROUND_WAIT_SECONDS,
    BUILTIN_SUBAGENTS,
    EDIT_SUBAGENT_NOTE,
    SUBAGENT_MAX_TURNS,
    AgentDelegationMixin,
    AgentEvents,
    AgentResponse,
    BackgroundTask,
    _max_subagent_depth,
    _SubagentEvents,
    still_running_note,
)
from joshu.core.agent_pipeline import (  # noqa: F401
    DENIALS_STOP,
    DENIALS_WARN,
    LOOP_STOP,
    LOOP_WARN,
    MAX_LSP_ERRORS,
    MAX_PARALLEL_TOOLS,
    PARALLEL_SAFE_TOOLS,
    STILL_BROKEN_AFTER,
    UNTRUSTED_LABEL,
    UNTRUSTED_TOOLS,
    AgentPipelineMixin,
    _NoWait,
    _parameter_summary,
    _Prepared,
    still_broken_note,
    truncate_output,
)
from joshu.core.agent_tools import (  # noqa: F401
    EXIT_PLAN_PROMPT,
    PLAN_ACCEPT_EDITS,
    PLAN_ASK_EDITS,
    PLAN_CHOICES,
    PLAN_KEEP,
    AgentToolsMixin,
)
from joshu.core.checkpoints import CheckpointStore
from joshu.core.config import get_config_manager
from joshu.core.costs import CostTracker
from joshu.core.images import build_user_content
from joshu.core.llm_client import (
    AssistantTurn,
    ChatClient,
    LLMError,
    create_chat_client,
    is_context_overflow,
    note_message,
)
from joshu.core.permissions import PermissionManager, PermissionMode
from joshu.core.skills import Skill, discover_skills, model_skills
from joshu.core.subagents import SubagentSpec, discover_subagents
from joshu.core.tool_executor import ToolExecutor
from joshu.core.tool_registry import ToolSpec, load_builtin_tools

logger = logging.getLogger(__name__)


@dataclass
class _RequestLoopState:
    """Mutable per-request counters and flags tracked across turns in `Agent._run()`."""

    tool_calls_before: int
    max_tokens: int
    stop_continues: int = 0
    verify_rounds: int = 0
    reviewed: bool = False
    length_continues: int = 0
    malformed_retries: int = 0
    told_still_running: bool = False


class Agent(
    AgentConversationMixin,
    AgentPipelineMixin,
    AgentDelegationMixin,
    AgentToolsMixin,
):
    """A tool-using conversational agent. One instance holds one conversation."""

    def __init__(
        self,
        client: Optional[ChatClient] = None,
        permissions: Optional[PermissionManager] = None,
        events: Optional[AgentEvents] = None,
        *,
        model: Optional[str] = None,
        provider: Optional[str] = None,
        max_turns: Optional[int] = None,
        max_tokens: Optional[int] = None,
        max_budget_usd: Optional[float] = None,
        max_request_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        context_window: Optional[int] = None,
        compact_threshold: Optional[float] = None,
        tool_output_limit: Optional[int] = None,
        tool_names: Optional[Sequence[str]] = None,
        system_prompt: Optional[str] = None,
        cwd: Optional[Path] = None,
        session_id: Optional[str] = None,
        is_subagent: bool = False,
        workspace: Optional[Path] = None,
        stream: bool = True,
        persist: bool = False,
        depth: int = 0,
        append_system_prompt: Optional[str] = None,
        _repo_map_text: Any = _UNSET,
        _subagents: Optional[Dict[str, SubagentSpec]] = None,
    ) -> None:
        """
        Args:
            client: Chat client; created from the environment when None
                (raises LLMError if no endpoint is configured)
            permissions: Permission gate; defaults to the configured mode with
                no approver (approval-required tools are denied)
            events: UI callbacks
            model: Model id used when creating the client
            provider: Provider name used when creating the client (see
                joshu.core.providers); defaults to the configured one
            max_budget_usd: Stop when the session has cost this much (0: no limit;
                default: the max_budget_usd setting)
            max_request_tokens: Stop a request that has used this many tokens
                (0: no limit; default: the max_request_tokens setting)
            tool_names: Restrict the agent to these tools (default: all enabled)
            system_prompt: Override the generated system prompt
            is_subagent: Sub-agents get the sub-agent prompt; they get the `task`
                tool (read-only sub-agents only) while `depth` is below the
                subagent_depth setting
            workspace: An editing sub-agent's worktree: its file tools and
                commands work there (and it gets the full agent prompt)
            stream: Stream text to events.on_text
            persist: Save the conversation after every request (see
                joshu.core.sessions) so it can be resumed
            depth: How many sub-agent levels below the main agent this one is
            append_system_prompt: Added at the end of the system prompt
                (--append-system-prompt)
        """
        config = get_config_manager()

        self.client = client or create_chat_client(model, provider)
        self.permissions = permissions or PermissionManager(
            PermissionMode.from_string(config.get("permission_mode", "default"))
        )
        self.events = events or AgentEvents()
        self.max_turns = max_turns or config.get("agent_max_turns", 50)
        self.max_tokens = max_tokens or config.get("max_tokens", 8192)
        self.max_budget_usd = float(
            max_budget_usd if max_budget_usd is not None else config.get("max_budget_usd", 0) or 0
        )
        self.max_request_tokens = int(
            max_request_tokens
            if max_request_tokens is not None
            else config.get("max_request_tokens", 0) or 0
        )
        configured = config.get("temperature")
        self.temperature = (
            temperature
            if temperature is not None
            else (float(configured) if configured is not None else 0.2)
        )
        from joshu.core.model_catalog import known_context_window

        # A named model's window, then the setting, then the model family's
        self.context_window = (
            context_window
            or getattr(self.client, "context_window", None)
            or (config.get("context_window") if config.is_set("context_window") else None)
            or known_context_window(getattr(self.client, "model", None))
            or config.get("context_window", 128000)
        )
        self.compact_threshold = compact_threshold or config.get("compact_threshold", 0.8)
        # Set by /effort for this session; None follows the `effort` setting
        self.effort: Optional[str] = None
        self.tool_output_limit = tool_output_limit or config.get("tool_output_limit", 16000)
        # Estimated tokens at which old tool results get cleared (0: never): the
        # setting, but never more than half the context window
        clear_at = int(config.get("clear_tool_results_at", 60000) or 0)
        self.clear_tool_results_at = min(clear_at, self.context_window // 2) if clear_at else 0
        self.cwd = cwd or Path.cwd()
        self.session_id = session_id or uuid.uuid4().hex[:12]
        self.title: Optional[str] = None  # set by /rename (else the first request)
        self._initial_title: str = ""  # first user request, preserved across compaction
        self._tools_cache_key: Optional[tuple] = None
        self._tools_cache: Optional[List[Dict[str, Any]]] = None
        self.created_at = datetime.now().isoformat(timespec="seconds")
        self.persist = persist and not is_subagent
        self.is_subagent = is_subagent
        self.depth = depth
        # Request number -> snapshot id in the hidden git repository
        # (joshu.core.shadow_checkpoints), saved with the session
        self.shadow_snapshots: Dict[int, str] = {}
        # Called at the start of each request; their non-empty answers are
        # added as notes (the editor's selection, see joshu.ide.review)
        self.context_providers: List[Callable[[], Optional[str]]] = []
        self._shadow: Any = None
        self._shadow_off = False
        self.workspace = Path(workspace).resolve() if workspace else None
        self.stream = stream

        self._registry = load_builtin_tools()
        self._formatter = ToolExecutor(self._registry)
        self._tool_names = set(tool_names) if tool_names is not None else None
        # Protects mutable tool / background-task collections shared with worker threads
        self._state_lock = threading.RLock()
        self._repo_map_lock = threading.Lock()
        self._local_tools: Dict[str, ToolSpec] = {}
        # Deferred (MCP) tools whose definitions the model has loaded
        self._loaded_tools: Set[str] = set()
        self._defer_mode = config.get("defer_mcp_tools", "auto")
        self.subagents: Dict[str, SubagentSpec] = {}
        self.skills: Dict[str, Skill] = {}
        self.auto_memory = False
        if is_subagent and depth < _max_subagent_depth(config):
            # A sub-agent may delegate in turn (to read-only sub-agents only)
            self.subagents = (
                dict(_subagents) if _subagents is not None else discover_subagents(self.cwd)
            )
            self._local_tools["task"] = self._make_task_tool()
        if not is_subagent:
            self.subagents = discover_subagents(self.cwd)
            self._local_tools["task"] = self._make_task_tool()
            self.skills = discover_skills(self.cwd)
            if model_skills(self.skills):
                self._local_tools["skill"] = self._make_skill_tool()
            self._local_tools["install_skill"] = self._make_install_skill_tool()
            self._local_tools["spawn_teammate"] = self._make_spawn_teammate_tool()
            if getattr(self.events, "can_ask_user", False):
                self._local_tools["ask_user"] = self._make_ask_user_tool()
                self._local_tools["exit_plan_mode"] = self._make_exit_plan_tool()
            self.auto_memory = bool(config.get("auto_memory", True))
            if self.auto_memory:
                self._local_tools["memory"] = self._make_memory_tool()
        self.self_review = bool(config.get("self_review", True)) and not is_subagent
        # Tests run before finishing (joshu.core.verify); off for the session
        # once the test runner turns out to be missing
        self._verify_off = False
        self._untested_edits = False
        self._ran_after_edit = False
        self._asked_self_check = False
        # Files left with errors by consecutive edits (to stop rewrite loops)
        self._broken_edits: Dict[Path, int] = {}
        # Timing of model calls and tools (saved with the session; `joshu trace`)
        self.trace: List[Dict[str, Any]] = []
        self._thinking_now = True
        self.last_verification: Optional[str] = None  # "passed" / "failed" this request
        self.thinking = str(config.get("thinking", "auto") or "auto").strip().lower()
        self.retry_broken_replies = bool(config.get("retry_broken_replies", True))
        # Set when a request edits a file or runs a command (see _start)
        self._changed_this_request = False
        if _repo_map_text is not _UNSET:
            self._repo_map_text: Optional[str] = _repo_map_text

        self._system_prompt_override = system_prompt
        self._append_system_prompt = (append_system_prompt or "").strip()
        self.messages: List[Dict[str, Any]] = [
            {"role": "system", "content": self._build_system_prompt()}
        ]
        self.usage: Dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cached_tokens": 0,
        }
        self.cost = CostTracker()
        self._pricing: Dict[str, Any] = config.get("model_pricing") or {}
        self.diagnostics_enabled = bool(config.get("diagnostics_enabled", True))
        self._diagnostic_commands: Dict[str, str] = {
            str(ext).lower() if str(ext).startswith(".") else f".{str(ext).lower()}": str(cmd)
            for ext, cmd in (config.get("diagnostics") or {}).items()
        }
        self.tool_call_count = 0
        self.checkpoints = CheckpointStore()
        # Notes for the model about things that happened outside the loop (e.g. undo)
        self._pending_notes: List[str] = []
        self._think_hard = False  # the request asked for more thinking (THINK_HARD)
        self._request_text = ""  # the user's current request (for the auto mode review)
        self._auto_client: Optional[ChatClient] = None
        self._auto_review_cache: Dict[tuple, Any] = {}
        if not is_subagent and self.permissions.reviewer is None:
            self.permissions.reviewer = self._review_action
        # Sub-agents started with task(background=true), by id
        self.background_tasks: Dict[str, BackgroundTask] = {}
        # Agent teams (joshu.core.team): the team this agent is in, and its name there
        self.team: Optional[Any] = None
        self.team_name = "lead"
        # Identical consecutive tool calls with identical results (loop detection)
        self._last_call: Optional[tuple] = None
        self._repeats = 0
        # Requests handled in this conversation; checkpoints are tagged with it
        self._request_count = 0
        # session_start hooks have run for this session
        self._session_started = False
        self._session_hooks_id: Optional[str] = None
        # Permission denials per tool in the current request (denial guard)
        self._denials: Dict[str, int] = {}
        self._usage_at_start: Dict[str, int] = {}
        self.parallel_tools = bool(config.get("parallel_tools", True))
        # Sub-agents running in parallel add their usage from worker threads
        self._usage_lock = threading.Lock()

    def run(self, prompt: str, images: Sequence[Path] = ()) -> AgentResponse:
        """
        Run one user request to completion.

        KeyboardInterrupt propagates to the caller, but the history is left
        valid so the conversation can continue. With `persist`, the
        conversation is saved afterwards, also when interrupted.
        """
        from joshu.hooks.dispatcher import dispatch_after_agent

        try:
            if self.workspace is not None:
                from joshu.tools.filesystem_tools import workspace

                with workspace(self.workspace):
                    response = self._run(prompt, images)
            else:
                response = self._run(prompt, images)
            dispatch_after_agent(self.session_id, prompt, response.text)
            return response
        finally:
            if self.persist and len(self.messages) > 1:
                self._save()

    def _run(self, prompt: str, images: Sequence[Path] = ()) -> AgentResponse:
        blocked, contexts = self._dispatch_request_hooks(prompt)
        if blocked is not None:
            return blocked

        state = self._prepare_request_messages(prompt, images, contexts)

        for turn_number in range(1, self.max_turns + 1):
            # Checked before each model call: after a tool round, never between
            # a call and its results
            limit = self._limit_reached()
            if limit is not None:
                self.messages.append({"role": "assistant", "content": limit})
                return AgentResponse(
                    text=limit,
                    metadata={
                        **self._metadata(turn_number - 1, state.tool_calls_before, "budget"),
                        "stopped": "budget",
                    },
                )

            turn = self._run_model_turn(state)

            if not turn.tool_calls:
                reply = self._handle_final_reply(prompt, turn, turn_number, state)
                if reply is not None:
                    return reply
                continue

            self._run_tool_calls(turn.tool_calls)
            if self.persist:
                # Also mid-request: a crash or a killed process keeps the work so far
                self._save()
            stopped = self._check_post_tool_stops(turn, turn_number, state)
            if stopped is not None:
                return stopped

        last_text = next(
            (m.get("content") for m in reversed(self.messages) if m.get("role") == "assistant"),
            "",
        )
        note = f"[Stopped after {self.max_turns} turns without finishing.]"
        return AgentResponse(
            text=f"{last_text}\n\n{note}".strip(),
            metadata={
                **self._metadata(self.max_turns, state.tool_calls_before, "max_turns"),
                "stopped": "max_turns",
            },
        )

    def _dispatch_request_hooks(self, prompt: str) -> Tuple[Optional[AgentResponse], List[str]]:
        """Run session_start (once) and before_agent hooks; return a block response if blocked."""
        from joshu.hooks.dispatcher import dispatch_before_agent, dispatch_session_start

        contexts: List[str] = []
        if not self._session_started:
            self._session_started = True
            start = dispatch_session_start(
                self.session_id,
                {
                    "cwd": str(self.cwd),
                    "model": getattr(self.client, "model", None),
                    "resumed": len(self.messages) > 1,
                },
            )
            if start.context:
                contexts.append(start.context)

        hook = dispatch_before_agent(self.session_id, prompt)
        if hook.should_block:
            message = (hook.response.message if hook.response else None) or "Blocked by hook."
            return AgentResponse(text=message, metadata={"blocked": True}), contexts
        if hook.context:
            contexts.append(hook.context)
        return None, contexts

    def _prepare_request_messages(
        self, prompt: str, images: Sequence[Path], contexts: List[str]
    ) -> _RequestLoopState:
        """Record checkpoints, append the user message with pending notes, and reset loop state."""
        self._request_count += 1
        if not self._initial_title:
            self._initial_title = " ".join(prompt.split())[:100]
        self._think_hard = bool(THINK_HARD.search(prompt))
        self._request_text = prompt
        self._auto_review_cache.clear()
        self.checkpoints.begin(prompt, self._request_count)
        self._shadow_snapshot(prompt)

        content = prompt
        notes = list(self._pending_notes)
        self._pending_notes = []
        notes += self._finished_background_tasks() + self._team_messages()
        for provider in self.context_providers:
            try:
                extra = provider()
            except Exception as e:  # a context source must never stop a request
                logger.debug(f"Context provider failed: {e}")
                extra = None
            if extra:
                notes.append(extra)
        if contexts:
            notes.append("[Context from hooks]\n" + "\n\n".join(contexts))
        if notes:
            content = "\n".join(notes) + "\n\n" + prompt
        self.messages.append({"role": "user", "content": build_user_content(content, images)})

        self._last_call, self._repeats = None, 0
        self._denials = {}
        self._usage_at_start = dict(self.usage)
        self._changed_this_request = False
        self._untested_edits = False
        self._ran_after_edit = False
        self._asked_self_check = False
        self.last_verification = None
        return _RequestLoopState(
            tool_calls_before=self.tool_call_count,
            max_tokens=self.max_tokens,
        )

    def _run_model_turn(self, state: _RequestLoopState) -> AssistantTurn:
        """Compact context, deliver async updates, invoke the model, and record turn telemetry."""
        self._maybe_compact()
        finished = self._finished_background_tasks() + self._team_messages()
        if finished:
            self.messages.append(note_message("\n\n".join(finished)))

        self.events.on_model_start()
        started = time.monotonic()
        turn, state.max_tokens = self._complete(state.max_tokens)
        self._trace_event(
            "model",
            getattr(self.client, "model", "") or "",
            time.monotonic() - started,
            prompt_tokens=int(turn.usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(turn.usage.get("completion_tokens", 0) or 0),
            thinking=self._thinking_now,
            tool_calls=len(turn.tool_calls),
            finish_reason=turn.finish_reason,
        )
        self._add_cost(turn.usage)
        self._measure_context(len(self.messages), turn.usage)
        self.messages.append(turn.to_message_dict())
        self.events.on_turn_end(turn)
        return turn

    def _handle_final_reply(
        self,
        prompt: str,
        turn: AssistantTurn,
        turn_number: int,
        state: _RequestLoopState,
    ) -> Optional[AgentResponse]:
        """Validate a tool-less assistant reply; return an `AgentResponse` or None to continue."""
        if turn.finish_reason == "length" and state.length_continues < MAX_LENGTH_CONTINUES:
            # Cut off mid-thought (reasoning models spend output tokens on
            # thinking): this is not an answer. Raise the limit and go on.
            state.length_continues += 1
            logger.info(f"Response cut off at {state.max_tokens} output tokens; continuing")
            self.messages.append(note_message(LENGTH_NOTE.format(limit=state.max_tokens)))
            state.max_tokens = min(state.max_tokens * 2, MAX_OUTPUT_TOKENS)
            return None

        note = (
            malformed_reply(turn.content, self._last_tool_failed(), self._changed_this_request)
            if self.retry_broken_replies
            else None
        )
        if note is not None and state.malformed_retries < MAX_MALFORMED_RETRIES:
            state.malformed_retries += 1
            logger.info("Final reply looks broken; sending it back")
            self.messages.append(note_message(note))
            return None

        reason = self._stop_hook_reason(prompt, turn.content, state.stop_continues)
        if reason is not None:
            # A stop hook sent the agent back to work
            state.stop_continues += 1
            self.messages.append(note_message(f"[Stop hook] {reason}"))
            return None

        if self._untested_edits and state.verify_rounds < MAX_VERIFY_ROUNDS:
            failure = self._verify()
            if failure is not None:
                state.verify_rounds += 1
                self.messages.append(note_message(failure))
                return None

        running = self.background_running()
        if running and not state.told_still_running:
            state.told_still_running = True
            self.messages.append(note_message(still_running_note(running)))
            return None

        if (
            self.self_review
            and self._changed_this_request
            and not state.reviewed
            and self.last_verification != "passed"
        ):
            state.reviewed = True
            self.messages.append(note_message(SELF_REVIEW_NOTE))
            return None

        return AgentResponse(
            text=turn.content,
            metadata=self._metadata(turn_number, state.tool_calls_before, turn.finish_reason),
        )

    def _check_post_tool_stops(
        self, turn: AssistantTurn, turn_number: int, state: _RequestLoopState
    ) -> Optional[AgentResponse]:
        """Stop the loop early if tool denials or repeated identical calls hit their guard limits."""
        if sum(self._denials.values()) >= DENIALS_STOP:
            note = (
                "[Stopped: tool calls kept being denied. Allow them (e.g. /permissions) "
                "or rephrase the request.]"
            )
            return AgentResponse(
                text=f"{turn.content}\n\n{note}".strip(),
                metadata={
                    **self._metadata(turn_number, state.tool_calls_before, "denied"),
                    "stopped": "denied",
                },
            )
        if self._repeats >= LOOP_STOP:
            note = (
                f"[Stopped: the same tool call returned the same result {self._repeats} "
                "times in a row.]"
            )
            return AgentResponse(
                text=f"{turn.content}\n\n{note}".strip(),
                metadata={
                    **self._metadata(turn_number, state.tool_calls_before, "loop"),
                    "stopped": "loop",
                },
            )
        return None

    def _shadow_repo(self) -> Any:
        """The project's snapshot repository, or None (off, a sub-agent, not a git repo)."""
        if self._shadow_off or self.is_subagent:
            return None
        if not get_config_manager().get("shadow_checkpoints", True):
            return None
        if self._shadow is None:
            from joshu.core.shadow_checkpoints import ShadowRepo

            self._shadow = ShadowRepo.for_project(Path(self.cwd))
            if self._shadow is None:
                self._shadow_off = True
        return self._shadow

    def _shadow_snapshot(self, prompt: str) -> None:
        """Record the project before this request, for /rewind."""
        shadow = self._shadow_repo()
        if shadow is None:
            return
        from joshu.core.shadow_checkpoints import ShadowError

        try:
            self.shadow_snapshots[self._request_count] = shadow.snapshot(prompt)
        except ShadowError as e:
            logger.warning(f"Project snapshots are off for this session: {e}")
            self._shadow_off = True

    def current_effort(self) -> Optional[str]:
        """
        The effort level for the next call: /effort, else the `effort`
        setting; "think hard" in the request raises it to at least high.
        """
        level = self.effort if self.effort is not None else get_config_manager().get("effort")
        level = str(level or "") or None
        if self._think_hard and level not in ("high", "xhigh", "max"):
            level = "high"
        return level

    def _complete(self, max_tokens: int) -> Tuple[AssistantTurn, int]:
        """
        One model turn. When a raised output limit is refused by the provider
        (some cap max_tokens), retry once with the configured limit.
        Returns the turn and the limit that was used.
        """
        request = dict(
            tools=self.request_tools() or None,
            temperature=self.temperature,
            on_text=self.events.on_text if self.stream else None,
            on_reasoning=self.events.on_reasoning if self.stream else None,
        )
        self._thinking_now = self._think_now()
        effort = self.current_effort()
        if not self._thinking_now:
            request["thinking"] = False
        if effort:
            request["effort"] = effort
        try:
            return self.client.complete(self.messages, max_tokens=max_tokens, **request), max_tokens
        except LLMError as e:
            # Longer than the model's context (the token estimate is rough):
            # summarize the conversation and try once more
            if is_context_overflow(e) and self._compact_after_overflow():
                logger.info(f"Context overflow ({e}); compacted and retrying")
                return (
                    self.client.complete(self.messages, max_tokens=max_tokens, **request),
                    max_tokens,
                )
            if max_tokens <= self.max_tokens or e.unavailable:
                raise
            logger.info(f"Output limit {max_tokens} refused ({e}); using {self.max_tokens}")
            limit = self.max_tokens
            return self.client.complete(self.messages, max_tokens=limit, **request), limit
