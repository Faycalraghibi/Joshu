"""Agent-owned tool definitions, deferred-tool loading, and tool-schema caching."""

from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any, Dict, List, Optional

from joshu.core.agent_delegation import BACKGROUND_WAIT_SECONDS, SUBAGENT_MAX_TURNS
from joshu.core.auto_memory import TYPES as MEMORY_TYPES
from joshu.core.auto_memory import run_memory_tool
from joshu.core.permissions import (
    PermissionManager,
    PermissionMode,
    allowed_in_plan_mode,
)
from joshu.core.skills import (
    SKILL_TOOL_DESCRIPTION,
    discover_skills,
    model_skills,
    run_skill_tool,
)
from joshu.core.tool_registry import ToolSpec

if TYPE_CHECKING:
    from joshu.core.agent_types import AgentHost as _AgentMixinBase
else:
    _AgentMixinBase = object

logger = logging.getLogger(__name__)

# exit_plan_mode: the user's choices, and the mode each one switches to
PLAN_ACCEPT_EDITS = "Yes, accept edits"
PLAN_ASK_EDITS = "Yes, ask before edits"
PLAN_KEEP = "No, keep planning"
PLAN_CHOICES = {
    PLAN_ACCEPT_EDITS: PermissionMode.ACCEPT_EDITS,
    PLAN_ASK_EDITS: PermissionMode.DEFAULT,
}
EXIT_PLAN_PROMPT = (
    "When your plan is ready, call exit_plan_mode with it: the user approves it (and you "
    "carry it out in the same request) or tells you what to change."
)


class AgentToolsMixin(_AgentMixinBase):
    """Local tool factories, deferred tool resolution, and cached OpenAI tool schemas."""

    if TYPE_CHECKING:
        _tools_cache: Optional[List[Dict[str, Any]]]
        _tools_cache_key: Optional[tuple]
        team: Optional[Any]

    def tool_specs(self) -> List[ToolSpec]:
        """Tools offered to the model (deferred tools only once loaded)."""
        specs = self._all_tool_specs()
        deferred = self.deferred_tools(specs)
        if not deferred:
            return specs
        hidden = {spec.name for spec in deferred}
        return [spec for spec in specs if spec.name not in hidden] + [self._load_tools_spec()]

    def request_tools(self) -> List[Dict[str, Any]]:
        """The tool definitions sent with a request (trimmed, see joshu.core.tool_schema)."""
        from joshu.core.config import get_config_manager

        available = tuple(
            spec.name for spec in self._registry.get_available_tools(enabled_only=True)
        )
        with self._state_lock:
            loaded_tools = frozenset(self._loaded_tools)
            local_tools = tuple(sorted(self._local_tools))
        key = (
            self.permissions.mode,
            loaded_tools,
            local_tools,
            tuple(sorted(self.skills)),
            available,
            tuple(str(r) for r in self.permissions.rules.deny),
            getattr(self.client, "model", ""),
            get_config_manager().get("edit_format", "auto"),
        )
        if self._tools_cache is not None and self._tools_cache_key == key:
            return self._tools_cache
        from joshu.core.tool_schema import lean_definition

        built = [lean_definition(spec.to_openai_format()) for spec in self.tool_specs()]
        self._tools_cache_key = key
        self._tools_cache = built
        return built

    def deferred_tools(self, specs: Optional[List[ToolSpec]] = None) -> List[ToolSpec]:
        """Tools whose definitions aren't sent until the model loads them."""
        from joshu.core.deferred_tools import DEFERRED_BUILTINS, server_of, should_defer

        if self.is_subagent:
            return []
        specs = specs if specs is not None else self._all_tool_specs()
        mcp = [spec for spec in specs if server_of(spec)]
        from joshu.core.config import get_config_manager
        from joshu.core.deferred_tools import patch_preferred

        offered = set()
        if patch_preferred(
            getattr(self.client, "model", ""), get_config_manager().get("edit_format", "auto")
        ):
            offered.add("apply_patch")
        deferred = [
            spec for spec in specs if spec.name in DEFERRED_BUILTINS and spec.name not in offered
        ]
        if should_defer(self._defer_mode, mcp):
            deferred += mcp
        with self._state_lock:
            loaded = set(self._loaded_tools)
        return [spec for spec in deferred if spec.name not in loaded]

    def _all_tool_specs(self) -> List[ToolSpec]:
        with self._state_lock:
            local_specs = list(self._local_tools.values())
            has_memory = "memory" in self._local_tools
        specs = [
            spec
            for spec in self._registry.get_available_tools(enabled_only=True)
            if (self._tool_names is None or spec.name in self._tool_names)
            # The `memory` tool replaces the older save_memory when auto memory is on
            and not (spec.name == "save_memory" and has_memory)
        ]
        specs.extend(
            spec
            for spec in local_specs
            if self._tool_names is None or spec.name in self._tool_names
        )
        if self.permissions.mode != PermissionMode.PLAN:
            specs = [s for s in specs if s.name != "exit_plan_mode"]
        # A tool denied outright (a deny rule without a pattern) isn't offered at all
        denied = {rule.tool for rule in self.permissions.rules.deny if rule.pattern is None}
        if denied:
            specs = [s for s in specs if s.name not in denied]
        if self.is_subagent and self.permissions.mode == PermissionMode.PLAN:
            # A read-only sub-agent isn't offered what it would be denied: it
            # tried them, and three denials ended it with no answer
            specs = [s for s in specs if allowed_in_plan_mode(s.name, s.requires_approval)]
        return specs

    def reload_skills(self) -> None:
        """Pick up skills installed or removed during the session."""
        if self.is_subagent:
            return
        self.skills = discover_skills(self.cwd)
        with self._state_lock:
            if model_skills(self.skills):
                self._local_tools["skill"] = self._make_skill_tool()
            else:
                self._local_tools.pop("skill", None)
        self._tools_cache_key = None
        self._tools_cache = None
        self.refresh_system_prompt()

    def _make_task_tool(self) -> ToolSpec:
        def task(
            description: str,
            prompt: str,
            agent: Optional[str] = None,
            edit: bool = False,
            background: bool = False,
        ) -> str:
            if background:
                if self.is_subagent:
                    return "Error: only the main agent can start background tasks"
                if edit and not self._can_edit_in_worktrees():
                    return "Error: editing sub-agents need a git repository, outside plan mode"
                return self._start_background_task(description, prompt, agent, edit=edit)
            if edit and self.is_subagent:
                return "Error: a sub-agent can only start read-only sub-agents (no edit=true)"
            if edit:
                return self._run_editing_task(description, prompt)
            if agent:
                spec = self.subagents.get(agent)
                if spec is None:
                    known = ", ".join(sorted(self.subagents)) or "none defined"
                    return f"Error: unknown agent '{agent}' (available: {known})"
                if spec.remote:
                    return spec.call_remote(prompt)
                sub_agent = self._make_defined_subagent(spec, description)
            else:
                sub_agent = self._make_subagent(
                    PermissionManager(PermissionMode.PLAN, approver=None),
                    description,
                    max_turns=SUBAGENT_MAX_TURNS,
                )
            try:
                response = sub_agent.run(prompt)
            finally:
                self._cleanup_subagent_hooks(sub_agent)
                self._add_usage(sub_agent.usage)
                with self._usage_lock:
                    self.cost.merge(sub_agent.cost)
            from joshu.hooks.dispatcher import dispatch_subagent_stop

            dispatch_subagent_stop(self.session_id, description, response.text)
            return response.text or "(the sub-agent returned no answer)"

        description = (
            "Delegate a focused task to a read-only sub-agent (e.g. a broad search across "
            "many files) and get back its answer. It sees only `prompt`: make it "
            "self-contained."
        )
        properties: Dict[str, Any] = {
            "description": {
                "type": "string",
                "description": "Short (3-5 word) label for the task",
            },
            "prompt": {
                "type": "string",
                "description": "Complete instructions for the sub-agent",
            },
        }
        if not self.is_subagent and self._can_edit_in_worktrees():
            description += (
                " With edit=true the sub-agent may edit files and run commands in its own git "
                "worktree (a copy of the project, uncommitted changes included); its changes are "
                "applied to the working tree when it finishes. Several independent edit tasks "
                "can run at once."
            )
            properties["edit"] = {
                "type": "boolean",
                "description": "Let the sub-agent change code, in its own worktree",
            }
        if not self.is_subagent:
            description += (
                " With background=true the sub-agent works while you go on; its answer "
                "reaches you in a later message (or read it with task_output). With edit=true "
                "too, it can't ask for approval: what would ask is refused."
            )
            properties["background"] = {
                "type": "boolean",
                "description": "Run it in the background and continue",
            }
        if self.subagents:
            listing = "\n".join(
                f"- {spec.name}: {spec.description}" for spec in self.subagents.values()
            )
            description += f"\n\nSpecialized agents (pass their name as `agent`):\n{listing}"
            properties["agent"] = {
                "type": "string",
                "enum": sorted(self.subagents),
                "description": "Name of a specialized agent to use (optional)",
            }

        return ToolSpec(
            name="task",
            description=description,
            parameters={
                "type": "object",
                "properties": properties,
                "required": ["description", "prompt"],
            },
            function=task,
            requires_approval=False,
        )

    def _make_spawn_teammate_tool(self) -> ToolSpec:
        def spawn_teammate(name: str, role: str, instructions: str, edit: bool = False) -> str:
            from joshu.core.team import LEAD, MAX_TEAMMATES, Member, Team, member_prompt

            name = str(name).strip().lower()
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,19}", name) or name in (LEAD, "all"):
                return "Error: name must be 1-20 letters, digits, - or _, starting with a letter"
            if edit and not self._can_edit_in_worktrees():
                return "Error: editing teammates need a git repository, outside plan mode"
            if self.team is None:
                self.team = Team(self._run_member)
                with self._state_lock:
                    self._local_tools["send_message"] = self._make_send_message_tool()
                    self._local_tools["team_tasks"] = self._make_team_tasks_tool()
                    self._loaded_tools.update({"send_message", "team_tasks"})
            team = self.team
            if name in team.members:
                return f"Error: there is already a teammate '{name}': send_message to it"
            if len(team.members) >= MAX_TEAMMATES:
                return f"Error: a team has at most {MAX_TEAMMATES} teammates"
            member = Member(name=name, description=str(role).strip(), edit=bool(edit))
            if not member.edit:
                member.agent = self._make_member_agent(member)
            others = [n for n in team.members] + [LEAD]
            first = member_prompt(name, member.description, others)
            team.add(member, f"{first}\n\nYour first task:\n{instructions}")
            return (
                f"Teammate {name} started ({'edits in its own worktree' if edit else 'read-only'}). "
                "Its answer comes to you when it finishes a run; talk to it with send_message, "
                "share work with team_tasks."
            )

        return ToolSpec(
            name="spawn_teammate",
            description=(
                "Start a teammate: a named sub-agent that works at the same time as you and "
                "keeps its conversation, for larger work split between several agents that "
                "need to talk (else use task). Teammates message each other and you "
                "(send_message) and share a task list (team_tasks). With edit=true it edits in "
                "its own git worktree, applied when each of its runs ends; it can't ask for "
                "approval, so what would ask is refused."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Short name, e.g. 'tests'"},
                    "role": {"type": "string", "description": "What it is responsible for"},
                    "instructions": {
                        "type": "string",
                        "description": "Its first task, self-contained",
                    },
                    "edit": {"type": "boolean", "description": "Let it change code"},
                },
                "required": ["name", "role", "instructions"],
            },
            function=spawn_teammate,
            requires_approval=False,
        )

    def _make_send_message_tool(self) -> ToolSpec:
        def send_message(to: str, message: str) -> str:
            if self.team is None:
                return "Error: there is no team"
            return self.team.send(self.team_name, str(to).strip().lower(), str(message))

        return ToolSpec(
            name="send_message",
            description=(
                "Send a message to a teammate (by name), the lead ('lead') or everyone ('all'). "
                "A working member gets it between its turns; an idle teammate starts working on it."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "to": {"type": "string", "description": "A teammate's name, 'lead' or 'all'"},
                    "message": {"type": "string", "description": "What to tell them"},
                },
                "required": ["to", "message"],
            },
            function=send_message,
            requires_approval=False,
        )

    def _make_team_tasks_tool(self) -> ToolSpec:
        def team_tasks(
            action: str = "list",
            title: str = "",
            task_id: int = 0,
            note: str = "",
            timeout: int = 300,
        ) -> str:
            if self.team is None:
                return "Error: there is no team"
            if action == "wait":
                return self._wait_for_team(min(max(1, int(timeout)), 600))
            return self.team.task_action(self.team_name, action, title, task_id, note)

        return ToolSpec(
            name="team_tasks",
            description=(
                "The team's shared task list and members. action: list (members and tasks), "
                "add (title), claim (task_id; before working on it), done (task_id, note), "
                "wait (until a message comes for you or, for the lead, every teammate is "
                "idle; timeout seconds, max 600)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["list", "add", "claim", "done", "wait"],
                    },
                    "title": {"type": "string"},
                    "task_id": {"type": "integer"},
                    "note": {"type": "string", "description": "With done: the outcome"},
                    "timeout": {"type": "integer", "description": "With wait: seconds"},
                },
                "required": ["action"],
            },
            function=team_tasks,
            requires_approval=False,
        )

    def _make_task_output_tool(self) -> ToolSpec:
        def task_output(task_id: str, wait: bool = False) -> str:
            with self._state_lock:
                record = self.background_tasks.get(str(task_id))
                if record is None:
                    known = ", ".join(self.background_tasks) or "none"
                    return f"Error: no background task '{task_id}' (started: {known})"
            if wait:
                record.done.wait(BACKGROUND_WAIT_SECONDS)
            if not record.done.is_set():
                seconds = int(time.monotonic() - record.started)
                return f"Task {record.id} ({record.description}) is still running ({seconds}s)."
            with self._state_lock:
                record.delivered = True
            return f"Task {record.id} ({record.description}) finished:\n{record.result}"

        return ToolSpec(
            name="task_output",
            description=(
                "The answer of a background task (task with background=true), or that it is "
                f"still running. wait=true waits for it (up to {BACKGROUND_WAIT_SECONDS}s)."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "task_id": {"type": "string", "description": "Id task returned"},
                    "wait": {"type": "boolean", "description": "Wait until it finishes"},
                },
                "required": ["task_id"],
            },
            function=task_output,
            requires_approval=False,
        )

    def _load_tools_spec(self) -> ToolSpec:
        from joshu.core.deferred_tools import (
            LOAD_TOOLS,
            LOAD_TOOLS_DESCRIPTION,
            LOAD_TOOLS_PARAMETERS,
            match,
        )

        def load_tools(names: Optional[List[str]] = None, query: str = "") -> Dict[str, Any]:
            deferred = self.deferred_tools()
            if isinstance(names, str):
                names = [names]
            found = match(deferred, names or [], query or "")
            if not found:
                return {
                    "success": False,
                    "error": "No matching tools. Not yet loaded: "
                    + ", ".join(sorted(s.name for s in deferred)),
                }
            with self._state_lock:
                self._loaded_tools.update(spec.name for spec in found)
            return {
                "success": True,
                "loaded": [spec.name for spec in found],
                "message": "These tools are now available; call them directly.",
            }

        return ToolSpec(
            name=LOAD_TOOLS,
            description=LOAD_TOOLS_DESCRIPTION,
            parameters=LOAD_TOOLS_PARAMETERS,
            function=load_tools,
            requires_approval=False,
        )

    def _make_ask_user_tool(self) -> ToolSpec:
        from joshu.core.ask import (
            ASK_TOOL_DESCRIPTION,
            PARAMETERS,
            AskError,
            format_answers,
            parse_questions,
        )

        def ask_user(questions: Any) -> str:
            try:
                parsed = parse_questions(questions)
            except AskError as e:
                return f"Error: {e}"
            return format_answers(parsed, self.events.ask_user(parsed))

        return ToolSpec(
            name="ask_user",
            description=ASK_TOOL_DESCRIPTION,
            parameters=PARAMETERS,
            function=ask_user,
            requires_approval=False,
        )

    def _make_exit_plan_tool(self) -> ToolSpec:
        def exit_plan_mode(plan: str) -> str:
            from joshu.core.ask import Question

            if self.permissions.mode != PermissionMode.PLAN:
                return "Not in plan mode: go ahead with the task."
            self.events.show_plan(str(plan))
            question = Question(
                "Carry out this plan?",
                options=[
                    (PLAN_ACCEPT_EDITS, "edits run without asking"),
                    (PLAN_ASK_EDITS, "you approve each edit and command"),
                    (PLAN_KEEP, "or type what to change"),
                ],
                header="Plan",
            )
            answers = self.events.ask_user([question])
            answer = answers[0] if answers else None
            choice = answer[0] if isinstance(answer, list) and answer else None
            mode = PLAN_CHOICES.get(str(choice)) if choice else None
            if mode is None:
                feedback = answer if isinstance(answer, str) and answer.strip() else ""
                return "The user didn't approve the plan yet; stay in plan mode. " + (
                    f"Their feedback: {feedback}" if feedback else "Ask what to change."
                )
            self.set_mode(mode)
            label = "accept edits" if mode == PermissionMode.ACCEPT_EDITS else "default"
            return (
                f"The user approved the plan. Plan mode is over (mode: {label}): you can edit "
                "files and run commands now. Carry out the plan."
            )

        return ToolSpec(
            name="exit_plan_mode",
            description=(
                "In plan mode, present your finished plan to the user for approval. If they "
                "approve, plan mode ends and you carry the plan out right away."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "plan": {
                        "type": "string",
                        "description": "The plan, in Markdown: the files to change and how",
                    }
                },
                "required": ["plan"],
            },
            function=exit_plan_mode,
            requires_approval=False,
        )

    def _make_install_skill_tool(self) -> ToolSpec:
        def install_skill(
            source: str, skills: Optional[List[str]] = None, scope: str = "project"
        ) -> str:
            from joshu.core.skill_install import (
                AddRequest,
                SkillInstallError,
                describe,
                install_skills,
                parse_add_command,
            )

            try:
                request = parse_add_command(source)
            except SkillInstallError:
                request = AddRequest(source=source)
            request.skills.extend(skills or [])
            request.global_ = request.global_ or scope == "user"
            try:
                result = install_skills(request, cwd=self.cwd)
            except SkillInstallError as e:
                return f"Error: {e}"
            if result.installed:
                self.reload_skills()
            return describe(result, request)

        return ToolSpec(
            name="install_skill",
            description=(
                "Download and install agent skills when the user asks to add one. Accepts what "
                "skill pages give: `npx skills add owner/repo --skill name`, a GitHub owner/repo "
                "or URL. Installed skills become available right away."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "owner/repo, a URL, or the full `npx skills add ...` command",
                    },
                    "skills": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Skill names to install from the source",
                    },
                    "scope": {
                        "type": "string",
                        "enum": ["project", "user"],
                        "description": "project (.agents/skills) or user (~/.joshu/skills)",
                    },
                },
                "required": ["source"],
            },
            function=install_skill,
            requires_approval=True,
        )

    def _make_skill_tool(self) -> ToolSpec:
        def skill(name: str, file: Optional[str] = None) -> str:
            return run_skill_tool(self.skills, name, file)

        return ToolSpec(
            name="skill",
            description=SKILL_TOOL_DESCRIPTION,
            parameters={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "enum": sorted(model_skills(self.skills))},
                    "file": {
                        "type": "string",
                        "description": "A supporting file of the skill (relative path)",
                    },
                },
                "required": ["name"],
            },
            function=skill,
            requires_approval=False,
        )

    def _make_memory_tool(self) -> ToolSpec:
        def memory(
            action: str,
            name: str = "",
            description: str = "",
            content: str = "",
            type: str = "project",
            scope: str = "project",
        ) -> Dict[str, Any]:
            return run_memory_tool(action, name, description, content, type, scope, self.cwd)

        return ToolSpec(
            name="memory",
            description=(
                "Save, read or delete your notes for future sessions (see Memory in the "
                "system prompt). save with an existing name replaces that memory."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["save", "read", "delete"]},
                    "name": {
                        "type": "string",
                        "description": "Short kebab-case slug, e.g. test-command",
                    },
                    "description": {
                        "type": "string",
                        "description": "One line for the index (save only)",
                    },
                    "content": {"type": "string", "description": "The memory (save only)"},
                    "type": {"type": "string", "enum": list(MEMORY_TYPES)},
                    "scope": {
                        "type": "string",
                        "enum": ["project", "user"],
                        "description": "project (default): this repository; user: every project",
                    },
                },
                "required": ["action", "name"],
            },
            function=memory,
            requires_approval=False,
        )
