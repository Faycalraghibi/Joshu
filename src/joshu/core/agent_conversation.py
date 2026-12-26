"""Conversation lifecycle, compaction, verification, thinking policy, and session state."""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from joshu.core.agent_delegation import EDIT_SUBAGENT_NOTE
from joshu.core.agent_tools import EXIT_PLAN_PROMPT
from joshu.core.auto_memory import memory_prompt
from joshu.core.checkpoints import Checkpoint, CheckpointStore
from joshu.core.compaction import SUMMARY_PREFIX, compact_messages, estimate_tokens
from joshu.core.config import get_config_manager
from joshu.core.costs import CostTracker, request_cost
from joshu.core.images import message_text
from joshu.core.llm_client import NOTE_KEY
from joshu.core.permissions import PermissionMode
from joshu.core.skills import skills_prompt
from joshu.core.system_prompt import build_system_prompt

if TYPE_CHECKING:
    from joshu.core.agent_types import AgentHost as _AgentMixinBase
else:
    _AgentMixinBase = object

logger = logging.getLogger(__name__)

MAX_TRACE = 5000  # trace entries kept per conversation
MAX_VERIFY_ROUNDS = 2  # test failures sent back per request
SELF_CHECK_NOTE = (
    "[Check your change] This project has no tests Joshu can run, and you haven't run "
    "anything since your last edit. Before finishing, check the change works: run it, or "
    "write a small script that exercises what you changed (with write_file), run it and "
    "read the output. Then finish."
)
# How many times stop hooks may send the agent back to work in one request
MAX_STOP_CONTINUES = 3
# Before finishing a request that changed files or ran commands, the agent is
# asked once to check its work against the request (the `self_review` setting)
SELF_REVIEW_NOTE = """[Self-check before you finish] Compare your work with the request before replying:
1. List each thing the request asked for (every file, function, call site, flag, removal) and confirm it is done.
2. Check the edge cases the request or the code's documentation mention (empty input, zero, negative numbers, boundaries, halves when rounding, input that should raise an error), with a quick check or the project's tests.
3. If the project has tests, run them.
Fix anything that is missing or wrong. If everything is done, reply with your final summary now."""
# A response cut off by the output limit: continue with a higher limit, this
# many times per request, up to this many output tokens
MAX_LENGTH_CONTINUES = 3
MAX_OUTPUT_TOKENS = 32768
LENGTH_NOTE = (
    "[Your last response was cut off at the output limit ({limit} tokens) before you "
    "finished. Continue from where you stopped. Keep your reasoning short and make the "
    "next tool call (or write the answer) now.]"
)
# A final reply that isn't one: the model wrote a tool call as text, or gave
# up with a few words right after a tool call failed (seen with small models)
MAX_MALFORMED_RETRIES = 2
TOOL_MARKUP = re.compile(
    r"</?(?:tool_call|tool_use|function_call|function|invoke|parameter)\b|<\|tool_call|"
    r'"name"\s*:\s*"\w+"\s*,\s*"(?:arguments|parameters)"'
)
TOOL_AS_TEXT_NOTE = (
    "[Your last message contains a tool call written as text, so it did not run. "
    "Call the tool through the tool-calling interface, or reply in plain words if "
    "you are done.]"
)
EMPTY_REPLY_NOTE = (
    "[Your reply was empty. Continue the task with the next tool call, or answer the user.]"
)
# The model says what it will do next, then stops without doing it
ANNOUNCED_STEP = re.compile(
    r"\b(let me(?! know)|i'?ll(?! leave| let you)|i will|i'm going to|i am going to|"
    r"next,? i|now i)\b",
    re.I,
)
ANNOUNCED_STEP_NOTE = (
    "[You described your next step but didn't call a tool, so nothing happened. Call the "
    "tool now, or give your final answer if you are done.]"
)
CUT_OFF_NOTE = (
    "[Your reply stopped in the middle (an unfinished sentence or code block), so it isn't "
    "an answer. Continue: carry on with the task (call tools for any changes), then reply.]"
)
AFTER_FAILURE_NOTE = (
    "[Your last tool call failed and your reply doesn't say what happens next. Read the "
    "error, fix the call and continue the task, or explain to the user why you can't.]"
)
# "think hard", "think harder", "ultrathink" in a request: it always thinks, with
# high reasoning effort where the provider has the setting
THINK_HARD = re.compile(r"\b(ultrathink|megathink|think\s+(?:really\s+)?hard(?:er)?)\b", re.I)

# Tools whose results are just more context: with thinking: auto, the call
# after a successful round of them doesn't think (a sub-agent's report or the
# user's answer is a decision point, so task and ask_user aren't here)
EXPLORE_TOOLS = {
    "read_file",
    "list_directory",
    "glob",
    "search_file_content",
    "code_nav",
    "load_tools",
    "write_todos",
}

SIDE_QUESTION_NOTE = (
    "[Side question from the user while you work. Answer it briefly from what you know "
    "so far, without tools; it is not a new task and doesn't change your current one.]\n\n"
)


def _without_code_blocks(text: str) -> str:
    """The text outside fenced code blocks (an answer can show tool-call syntax in one)."""
    return re.sub(r"```.*?(```|$)", "", text, flags=re.S)


def _only_announces(text: str) -> bool:
    """
    The whole reply is an announced next step ("Let me read the tests.", "I'll
    check the config:"): one short sentence, or ending in ':' or '...'. An
    explanation that also says "I will ..." is an answer.
    """
    text = text.strip()
    if len(text) >= 600 or not ANNOUNCED_STEP.search(text[-300:]):
        return False
    if text.endswith((":", "...", "\u2026")):
        return True
    sentences = [s for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    return len(sentences) <= 1


def looks_cut_off(text: str) -> bool:
    """
    A reply that stops mid-way: an open code fence, a last line with an
    unclosed bracket, or a last word followed by ':' or ','. Seen when a
    stream ends early ("... B.end (1.1") with finish_reason "stop".
    Brackets inside `inline code` and frowning faces don't count.
    """
    text = text.rstrip()
    if not text:
        return False
    if text.count("```") % 2:
        return True
    last = re.sub(r"`[^`]*`", "", text.splitlines()[-1])
    last = re.sub(r"[:;=]-?[(\[]", "", last)
    if last.count("(") > last.count(")") or last.count("[") > last.count("]"):
        return True
    return text[-1] in ",:" and not last.lstrip().startswith(("#", "|", "-", "*"))


def _answerable(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    The conversation up to its last complete exchange: an assistant turn whose
    tool calls don't all have results yet (a tool is running) is left out, so
    the history is valid to send.
    """
    answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        calls = message.get("tool_calls") or []
        if message.get("role") == "assistant" and any(c.get("id") not in answered for c in calls):
            return messages[:index]
    return messages


def malformed_reply(
    content: str, last_tool_failed: bool, changed_anything: bool = True
) -> Optional[str]:
    """The note that sends a broken final reply back to the model, or None."""
    text = (content or "").strip()
    if TOOL_MARKUP.search(_without_code_blocks(text)):
        return TOOL_AS_TEXT_NOTE
    if last_tool_failed and len(text) < 80:
        return AFTER_FAILURE_NOTE
    if not text:
        return EMPTY_REPLY_NOTE
    # "Let me read the files..." as the whole answer, before doing anything
    if not changed_anything and _only_announces(text):
        return ANNOUNCED_STEP_NOTE
    if looks_cut_off(text):
        return CUT_OFF_NOTE
    return None


def _tool_failed(output: Any) -> bool:
    text = str(output or "").lstrip()
    # The tools' error forms ("Error: ...", "Error executing ..."), not any
    # output that starts with the word
    if re.match(r"Error(?::| executing| parsing)|Permission denied", text):
        return True
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("success") is False


@dataclass
class Rewind:
    """What `Agent.rewind` removed."""

    prompts: List[str]
    files: List[Path]
    # Set when a project snapshot was restored (shell changes undone too):
    # the snapshot of the state just before the rewind
    restore_point: Optional[str] = None


class AgentConversationMixin(_AgentMixinBase):
    """Conversation state, compaction, verification, system prompt assembly, and trace/cost tracking."""

    def set_mode(self, mode: PermissionMode) -> None:
        """Switch permission mode; the system prompt is updated to match."""
        self.permissions.mode = mode
        self._tools_cache_key = None
        self._tools_cache = None
        self.messages[0] = {"role": "system", "content": self._build_system_prompt()}

    def undo(self) -> Optional[Checkpoint]:
        """
        Revert the file edits made for the most recent request that edited files.

        The model is told about it at the start of the next request.

        Returns:
            The undone checkpoint (its `files` are the restored paths), or None
            when there is nothing to undo.
        """
        checkpoint = self.checkpoints.undo()
        if checkpoint is not None:
            paths = ", ".join(str(self._display_path(p)) for p in checkpoint.files)
            self._pending_notes.append(
                f"[Note: the user undid your file changes for the request "
                f"{checkpoint.prompt!r}. Restored: {paths}. Re-read files before editing them.]"
            )
        return checkpoint

    def requests(self) -> List[str]:
        """The user's requests in the current history, oldest first."""
        return [message_text(self.messages[i].get("content")) for i in self._request_indices()]

    def rewind(self, count: int = 1) -> Optional[Rewind]:
        """
        Remove the last `count` requests (and everything after them) from the
        conversation and restore the files the agent edited while handling them.

        Requests summarized away by compaction can't be rewound. Changes made
        by shell commands aren't tracked and stay.

        Returns:
            What was removed, or None when there is nothing to rewind.
        """
        indices = self._request_indices()
        if count < 1 or not indices:
            return None
        count = min(count, len(indices))
        cut = indices[-count]
        removed = [
            message_text(m.get("content")) for m in self.messages[cut:] if self._is_request(m)
        ]
        self.messages = self.messages[:cut]
        first_removed = self._request_count - count + 1
        undone = self.checkpoints.undo_since(first_removed)
        changed = {p for c in undone for p in c.files}
        restored = self._shadow_rewind(first_removed)
        changed |= set(restored or [])
        self._request_count = first_removed - 1
        self._pending_notes = []
        files = sorted(changed, key=str)
        if self.persist:
            self._save()
        restore_point = (
            getattr(self._shadow, "restore_point", None) if restored is not None else None
        )
        return Rewind(prompts=removed, files=files, restore_point=restore_point)

    def _shadow_rewind(self, first_removed: int) -> Optional[List[Path]]:
        """
        Restore the project snapshot taken before request `first_removed`
        (undoes shell changes too). The changed paths, or None when there was
        no snapshot to restore.
        """
        snapshot = self.shadow_snapshots.get(first_removed)
        for number in [n for n in self.shadow_snapshots if n >= first_removed]:
            del self.shadow_snapshots[number]
        shadow = self._shadow_repo()
        if snapshot is None or shadow is None:
            return None
        from joshu.core.shadow_checkpoints import ShadowError

        try:
            return shadow.restore(snapshot)
        except ShadowError as e:
            logger.warning(f"Could not restore the project snapshot: {e}")
            return None

    def compact(self, focus: str = "") -> Optional[tuple]:
        """
        Summarize the conversation now, keeping the last request verbatim.

        Returns:
            (tokens before, tokens after), or None when there was nothing to compact.
        """
        before = estimate_tokens(self.messages)
        compacted = compact_messages(
            self.messages, self.client, keep_recent=1, focus=focus, on_usage=self._add_cost
        )
        if compacted is self.messages:
            return None
        self.messages = compacted
        after = estimate_tokens(compacted)
        self.events.on_compact(before, after)
        if self.persist:
            self._save()
        return before, after

    def _request_indices(self) -> List[int]:
        """Positions of the user's requests that are still verbatim in the history."""
        return [i for i, m in enumerate(self.messages) if i > 0 and self._is_request(m)]

    @staticmethod
    def _is_request(message: Dict[str, Any]) -> bool:
        if message.get("role") != "user" or message.get(NOTE_KEY):
            return False  # a note from the harness, not something the user asked
        return not message_text(message.get("content")).startswith(SUMMARY_PREFIX)

    def reset(self) -> None:
        """
        Start a new conversation in a new session (keeps settings and session
        approvals). The previous conversation stays saved under its own id.
        """
        self.end_session()
        self.session_id = uuid.uuid4().hex[:12]
        self.created_at = datetime.now().isoformat(timespec="seconds")
        self.title = None
        self._initial_title = ""
        self.tool_call_count = 0
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "cached_tokens": 0}
        self.cost = CostTracker()
        self.checkpoints = CheckpointStore()
        self.shadow_snapshots = {}
        self._pending_notes = []
        self._request_count = 0
        # Nothing from the old conversation leaks into the new one
        with self._state_lock:
            self.background_tasks = {}
            self._loaded_tools = set()
            for name in ("task_output", "send_message", "team_tasks"):
                self._local_tools.pop(name, None)
        self.team = None
        self.trace = []
        self._tools_cache_key = None
        self._tools_cache = None
        self._auto_review_cache.clear()
        self._broken_edits = {}
        self._verify_off = False
        self.messages = [{"role": "system", "content": self._build_system_prompt()}]

    def restore(self, session: Dict[str, Any]) -> None:
        """
        Continue a saved conversation (see joshu.core.sessions.load_session).

        The system prompt is rebuilt for the current environment.
        """
        self.session_id = session["id"]
        self.created_at = session.get("created_at", self.created_at)
        self.title = session.get("title") if session.get("renamed") else None
        self._initial_title = str(session.get("title") or "")
        self.messages = [self.messages[0]] + list(session["messages"])
        for key, value in (session.get("usage") or {}).items():
            if key in self.usage:
                self.usage[key] = value
        self.cost = CostTracker.from_dict(session.get("cost"))
        self.trace = list(session.get("trace") or [])
        self._request_count = len(self._request_indices())
        self.shadow_snapshots = {
            int(k): str(v) for k, v in (session.get("shadow_snapshots") or {}).items()
        }

    def save(self) -> None:
        """Persist the current conversation to session storage."""
        self._save()

    def display_path(self, path: Path) -> Path:
        """Return a path relative to the agent's working directory when possible."""
        return self._display_path(path)

    def add_note(self, note: str) -> None:
        """Queue a harness note to prepend to the next user request."""
        self._pending_notes.append(note)

    def _save(self) -> None:
        from joshu.core.sessions import save_session

        try:
            save_session(self)
        except OSError as e:
            logger.warning(f"Could not save session {self.session_id}: {e}")

    def fork(self) -> str:
        """
        Continue in a copy of this conversation (a new session); the original
        stays saved as it is. Returns the original's id.
        """
        original = self.session_id
        if self.persist and len(self.messages) > 1:
            self._save()
        self.session_id = uuid.uuid4().hex[:12]
        self.created_at = datetime.now().isoformat(timespec="seconds")
        if self.title:
            self.title = f"{self.title} (fork)"
        if self.persist and len(self.messages) > 1:
            self._save()
        return original

    def last_reply(self) -> str:
        """The latest reply with text (for /copy)."""
        for message in reversed(self.messages):
            if message.get("role") == "assistant" and str(message.get("content") or "").strip():
                return str(message["content"])
        return ""

    def side_question(self, question: str) -> str:
        """
        Answer a question about the conversation without changing it (/btw):
        no tools, nothing added to the history, while a request may be running.
        """
        snapshot = _answerable(list(self.messages))
        snapshot.append({"role": "user", "content": SIDE_QUESTION_NOTE + question})
        turn = self.client.complete(
            snapshot, None, max_tokens=min(self.max_tokens, 2048), temperature=self.temperature
        )
        self._add_usage(turn.usage)
        with self._usage_lock:
            self.cost.add(
                request_cost(turn.usage, getattr(self.client, "model", ""), self._pricing)
            )
        return (turn.content or "").strip()

    def end_session(self) -> None:
        """Tell session_end hooks this conversation is over (if it started)."""
        from joshu.hooks.dispatcher import dispatch_session_end

        if self._session_started and not self.is_subagent:
            dispatch_session_end(self.session_id, {"cwd": str(self.cwd)})
            self._session_started = False

    def refresh_system_prompt(self) -> None:
        """Rebuild the system prompt (after settings such as the output style change)."""
        if self.messages and self.messages[0].get("role") == "system":
            self.messages[0] = {"role": "system", "content": self._build_system_prompt()}

    def _repo_map(self) -> Optional[str]:
        """The project map, built once per conversation (see joshu.core.repo_map)."""
        if hasattr(self, "_repo_map_text"):
            return self._repo_map_text
        with self._repo_map_lock:
            if not hasattr(self, "_repo_map_text"):
                from joshu.core.repo_map import build_repo_map

                try:
                    mode = str(get_config_manager().get("repo_map", "auto"))
                    self._repo_map_text = build_repo_map(self.cwd, mode)
                except Exception as e:  # never let the map stop the agent
                    logger.debug(f"No project map: {e}")
                    self._repo_map_text = None
            return self._repo_map_text

    def _build_system_prompt(self) -> str:
        prompt = self._generated_system_prompt()
        if self._append_system_prompt:
            prompt = f"{prompt}\n\n{self._append_system_prompt}"
        return prompt

    def _generated_system_prompt(self) -> str:
        if self._system_prompt_override is not None:
            return self._system_prompt_override
        sections = []
        from joshu.core.output_styles import style_instructions

        style = style_instructions(get_config_manager().get("output_style"), self.cwd)
        if style and not self.is_subagent:
            sections.append(style)
        if self.skills:
            sections.append(skills_prompt(self.skills))
        if self.auto_memory:
            sections.append(memory_prompt(self.cwd))
        with self._state_lock:
            local_names = set(self._local_tools)
        if "ask_user" in local_names:
            from joshu.core.ask import ASK_PROMPT_RULE

            sections.append(ASK_PROMPT_RULE)
        if "exit_plan_mode" in local_names and self.permissions.mode == PermissionMode.PLAN:
            sections.append(EXIT_PLAN_PROMPT)
        repo_map = self._repo_map()
        if repo_map:
            sections.append(repo_map)
        deferred = self.deferred_tools()
        if deferred:
            from joshu.core.deferred_tools import index_prompt

            sections.append(index_prompt(deferred))
        if self.workspace is not None:
            sections.append(EDIT_SUBAGENT_NOTE)
        return build_system_prompt(
            self.cwd,
            plan_mode=self.permissions.mode == PermissionMode.PLAN,
            subagent=self.is_subagent and self.workspace is None,
            sections=sections,
        )

    def _measure_context(self, sent: int, usage: Dict[str, Any]) -> None:
        """Remember the prompt size the provider reported for the first `sent` messages."""
        prompt = int(usage.get("prompt_tokens", 0) or 0)
        if prompt > 0:
            self._measured_context = (self.messages, sent, prompt)

    def context_tokens(self) -> int:
        """
        Tokens the next request will send: the provider's count for the last
        request (system prompt and tools included) plus an estimate of the
        messages added since; an estimate of everything when there is no count.
        """
        measured = getattr(self, "_measured_context", None)
        if measured is not None:
            messages, sent, prompt = measured
            if messages is self.messages and len(self.messages) >= sent:
                return prompt + estimate_tokens(self.messages[sent:])
        return estimate_tokens(self.messages)

    def _maybe_compact(self) -> None:
        tokens = self.context_tokens()
        # Cheapest first: clear old tool results; summarize only if still too big
        if self.clear_tool_results_at and tokens >= self.clear_tool_results_at:
            if self._pre_compress_blocked("clear", tokens):
                return
            from joshu.core.context_editing import clear_old_tool_results

            cleared, count, freed = clear_old_tool_results(self.messages)
            if count:
                self.messages = cleared
                self.events.on_context_cleared(count, freed)
                tokens = self.context_tokens()
        if tokens < self.context_window * self.compact_threshold:
            return
        if self._pre_compress_blocked("summarize", tokens):
            return
        self._summarize(tokens)

    def _summarize(self, tokens: int) -> bool:
        """
        Replace older turns with a summary. A failed summary call leaves the
        conversation as it is (the request goes on) instead of ending it.
        """
        try:
            compacted = compact_messages(self.messages, self.client, on_usage=self._add_cost)
        except Exception as e:
            logger.warning(f"Summarizing the conversation failed, kept it as is: {e}")
            return False
        if compacted is self.messages:
            return False
        self.messages = compacted
        self.events.on_compact(tokens, estimate_tokens(compacted))
        return True

    def _compact_after_overflow(self) -> bool:
        """After the provider said the request is too long: clear old results, then summarize."""
        from joshu.core.context_editing import clear_old_tool_results

        tokens = estimate_tokens(self.messages)
        cleared, count, freed = clear_old_tool_results(self.messages)
        if count:
            self.messages = cleared
            self.events.on_context_cleared(count, freed)
            remaining = estimate_tokens(self.messages)
            if remaining < self.context_window * self.compact_threshold:
                return True
            tokens = remaining
        return self._summarize(tokens) or bool(count)

    def _pre_compress_blocked(self, kind: str, tokens: int) -> bool:
        """Run pre_compress hooks; True when one blocks the clearing/summary."""
        from joshu.hooks.dispatcher import dispatch_pre_compress

        hook = dispatch_pre_compress(
            self.session_id, {"kind": kind, "tokens": tokens, "window": self.context_window}
        )
        return hook.should_block

    def _add_cost(self, usage: Dict[str, int]) -> None:
        """Usage and cost of a call made for the agent (summary, review), not a turn."""
        self._add_usage(usage)
        cost = request_cost(usage, getattr(self.client, "model", ""), self._pricing)
        with self._usage_lock:
            self.cost.add(cost)
        from joshu.core.telemetry import get_telemetry

        exporter = get_telemetry()
        if exporter is not None and isinstance(cost, (int, float)):
            exporter.add_cost(float(cost), str(getattr(self.client, "model", "")))

    def _add_usage(self, usage: Dict[str, int]) -> None:
        with self._usage_lock:
            for key in ("prompt_tokens", "completion_tokens", "cached_tokens"):
                self.usage[key] += usage.get(key, 0)

    def _can_run_commands(self) -> bool:
        """Could a check command run now (bypass mode, or someone to approve it)?"""
        return (
            self.permissions.mode == PermissionMode.BYPASS or self.permissions.approver is not None
        )

    def _verify(self) -> Optional[str]:
        """
        Run the project's tests after edits the agent didn't test: the note
        that sends a failure back, or None (passed, no tests, not allowed).
        """
        from joshu.core.verify import configured_command, failure_note, runner_missing
        from joshu.tools.shell_tool import run_shell_command

        self._untested_edits = False
        if self._verify_off:
            return None
        setting = str(get_config_manager().get("verify_command", "") or "").strip().lower()
        if setting in ("off", "false", "none", "no"):
            return None  # no checks at all, not even the agent's own
        root = self.workspace or self.cwd
        command = configured_command(root)
        if not command:
            # No tests to run: ask once for a check of its own, if it can run one
            if self._ran_after_edit or self._asked_self_check or not self._can_run_commands():
                return None
            self._asked_self_check = True
            return SELF_CHECK_NOTE
        decision = self.permissions.check(
            "run_shell_command", {"command": command}, requires_approval=True
        )
        if not decision.allowed:
            return None
        arguments = {"command": command}
        self.events.on_tool_start("run_shell_command", arguments)
        timeout = int(get_config_manager().get("verify_timeout", 300) or 300)
        result = run_shell_command(command, timeout=timeout, cwd=str(root))
        output = "\n".join(
            part
            for part in (str(result.get("stdout") or ""), str(result.get("stderr") or ""))
            if part
        )
        code = result.get("exit_code")
        self.events.on_tool_end(
            "run_shell_command",
            json.dumps({"exit_code": code, "stdout": output[-4000:], "stderr": ""}),
            code == 0,
        )
        if code == 0:
            self.last_verification = "passed"
            return None
        if (
            runner_missing(output, code)
            or code is None
            and "timed out" not in str(result.get("error", ""))
        ):
            logger.info(f"Not verifying this session: `{command}` can't run here")
            self._verify_off = True
            return None
        self.last_verification = "failed"
        self._untested_edits = True  # still failing: check again before finishing
        return failure_note(command, code, output or str(result.get("error") or ""))

    def _trace_event(self, kind: str, name: str, seconds: float, **details: Any) -> None:
        """One entry of the trace: what ran, when, for how long (see joshu.core.trace)."""
        entry = {
            "kind": kind,
            "name": name,
            "request": self._request_count,
            "at": datetime.now().isoformat(timespec="milliseconds"),
            "seconds": round(seconds, 3),
            **details,
        }
        with self._usage_lock:
            self.trace.append(entry)
            if len(self.trace) > MAX_TRACE:
                del self.trace[: len(self.trace) - MAX_TRACE]
        from joshu.core.telemetry import get_telemetry

        exporter = get_telemetry()
        if exporter is not None:
            exporter.record(entry, self.session_id)

    def _think_now(self) -> bool:
        """
        Whether the next call may think (the `thinking` setting). auto skips
        it only right after a round of read-only tools that all succeeded:
        exploring, where thinking is most of the call's time. The first call
        of a request, notes, failures, edits and shell output all think.
        """
        if self._think_hard:  # asked for in the request: overrides the setting
            return True
        if self.thinking == "off":
            return False
        if self.thinking != "auto":
            return True
        results = []
        preceding = None
        for message in reversed(self.messages):
            if message.get("role") == "tool":
                results.append(message)
                continue
            if message.get("role") == "assistant":
                preceding = message
            break
        if not results or preceding is None:
            return True
        names = {
            call.get("id"): (call.get("function") or {}).get("name", "")
            for call in preceding.get("tool_calls") or []
        }
        return not all(
            names.get(m.get("tool_call_id")) in EXPLORE_TOOLS and not _tool_failed(m.get("content"))
            for m in results
        )

    def _last_tool_failed(self) -> bool:
        """Did a tool result just before the latest reply report a failure?"""
        failed = False
        for message in reversed(self.messages[:-1]):
            if message.get("role") != "tool":
                break
            failed = failed or _tool_failed(message.get("content"))
        return failed

    def _limit_reached(self) -> Optional[str]:
        """Why the spending limits stop the request now, or None."""
        if self.max_budget_usd > 0 and self.cost.total_usd >= self.max_budget_usd:
            return (
                f"[Stopped: the session's budget of ${self.max_budget_usd:.2f} is spent "
                f"(${self.cost.total_usd:.4f}). Raise max_budget_usd to continue.]"
            )
        if self.max_request_tokens > 0:
            used = sum(
                self.usage.get(key, 0) - self._usage_at_start.get(key, 0)
                for key in ("prompt_tokens", "completion_tokens")
            )
            if used >= self.max_request_tokens:
                return (
                    f"[Stopped: this request used {used:,} tokens, over the limit of "
                    f"{self.max_request_tokens:,} (max_request_tokens).]"
                )
        return None

    def _metadata(self, turns: int, tool_calls_before: int, finish_reason: Any) -> Dict[str, Any]:
        return {
            "turns": turns,
            "tool_calls": self.tool_call_count - tool_calls_before,
            "finish_reason": finish_reason,
            "usage": dict(self.usage),
            "request_usage": {
                key: self.usage.get(key, 0) - self._usage_at_start.get(key, 0)
                for key in ("prompt_tokens", "completion_tokens", "cached_tokens")
            },
            "cost_usd": round(self.cost.total_usd, 6) if self.cost.known else None,
            "model": getattr(self.client, "model", None),
            "session_id": self.session_id,
            "verification": self.last_verification,
        }

    def _stop_hook_reason(self, prompt: str, response: str, continues: int) -> Optional[str]:
        """Why a stop hook wants the agent to keep working, or None to finish."""
        from joshu.hooks.dispatcher import dispatch_stop

        if continues >= MAX_STOP_CONTINUES:
            return None
        hook = dispatch_stop(self.session_id, prompt, response, continues)
        if not hook.should_block:
            return None
        return (hook.response.message if hook.response else None) or (
            "A stop hook asked you to keep working before finishing."
        )
