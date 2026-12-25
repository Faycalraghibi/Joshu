"""
Permission gate between the agent loop and tool execution.

Every tool call the model requests goes through PermissionManager.check() before
it runs. Read-only tools run freely; edits and shell commands ask the user
(unless the mode or a session rule allows them); plan mode denies anything that
changes state.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from joshu.core.permission_previews import _multi_edit_preview as _multi_edit_preview
from joshu.core.permission_previews import _notebook_preview as _notebook_preview
from joshu.core.permission_previews import _patch_preview as _patch_preview
from joshu.core.permission_previews import _replace_preview as _replace_preview
from joshu.core.permission_previews import _short as _short
from joshu.core.permission_previews import _write_preview as _write_preview
from joshu.core.permission_previews import build_preview as build_preview
from joshu.core.permission_rules import _RULE_PATTERN as _RULE_PATTERN
from joshu.core.permission_rules import _RULE_SUBJECT as _RULE_SUBJECT
from joshu.core.permission_rules import EDIT_TOOLS as EDIT_TOOLS
from joshu.core.permission_rules import PATCH_TOOL as PATCH_TOOL
from joshu.core.permission_rules import READ_ONLY_TOOLS as READ_ONLY_TOOLS
from joshu.core.permission_rules import SHELL_TOOL as SHELL_TOOL
from joshu.core.permission_rules import PermissionRule as PermissionRule
from joshu.core.permission_rules import PermissionRules as PermissionRules
from joshu.core.permission_rules import (
    _command_part_arguments as _command_part_arguments,
)
from joshu.core.permission_rules import _url_matches as _url_matches
from joshu.core.permission_rules import edit_paths as edit_paths
from joshu.core.permission_rules import tool_rule_names as tool_rule_names
from joshu.core.safety import (
    SHELL_INTERPRETERS,
    assess_command_safety,
    is_shell_interpreter,
    program_name,
)

logger = logging.getLogger(__name__)


def allowed_in_plan_mode(tool_name: str, requires_approval: bool) -> bool:
    """Whether plan mode (read-only) lets this tool run."""
    return tool_name in READ_ONLY_TOOLS or (
        not requires_approval and tool_name not in EDIT_TOOLS and tool_name != SHELL_TOOL
    )


def is_memory_write(tool_name: str, arguments: Dict[str, Any]) -> bool:
    """A call that saves or deletes a memory (read in every later session)."""
    if tool_name == "save_memory":
        return True
    return tool_name == "memory" and str(arguments.get("action", "")).lower() != "read"


class PermissionMode(str, Enum):
    """How much the agent may do without asking."""

    DEFAULT = "default"  # ask before edits, shell and other approval-required tools
    ACCEPT_EDITS = "accept_edits"  # file edits run freely; shell still asks
    PLAN = "plan"  # read-only: anything that changes state is denied
    AUTO = "auto"  # edits run; other actions that would ask are reviewed by a model
    BYPASS = "bypass"  # everything runs, except commands flagged unsafe

    @classmethod
    def from_string(cls, value: str) -> "PermissionMode":
        normalized = value.strip().lower().replace("-", "_")
        for mode in cls:
            if mode.value == normalized:
                return mode
        valid = ", ".join(m.value for m in cls)
        raise ValueError(f"Unknown permission mode '{value}'. Valid modes: {valid}")


class ApprovalChoice(str, Enum):
    """User's answer to an approval prompt."""

    YES = "yes"
    ALWAYS = "always"  # yes, and stop asking for this tool (or command) this session
    ALWAYS_PROJECT = "always_project"  # like ALWAYS, saved for later sessions in this project
    NO = "no"


@dataclass
class ApprovalRequest:
    """What the user is asked to approve."""

    tool_name: str
    arguments: Dict[str, Any]
    preview: str  # diff, command, or argument summary
    warning: Optional[str] = None  # set when the safety check flagged the call
    # What the user said to do instead when declining (sent to the model)
    feedback: Optional[str] = None


@dataclass
class PermissionDecision:
    """Outcome of a permission check."""

    allowed: bool
    reason: str = ""


Approver = Callable[[ApprovalRequest], ApprovalChoice]


def project_approvals_file(cwd: Optional[Path] = None) -> Path:
    """
    Where a project's "don't ask again" answers are saved: under JOSHU_HOME,
    never in the project, so a cloned repository can't approve its own commands.
    """
    from joshu.core.auto_memory import project_key
    from joshu.core.paths import joshu_home

    return joshu_home() / "projects" / project_key(cwd) / "approvals.json"


def _read_approvals(path: Path) -> Dict[str, List[str]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        name: [str(v) for v in data.get(name) or [] if isinstance(v, str)]
        for name in ("tools", "commands")
    }


def _save_approval(path: Path, kind: str, value: str) -> None:
    saved = _read_approvals(path)
    if value in saved[kind]:
        return
    saved[kind].append(value)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(saved, indent=2), encoding="utf-8")
    except OSError as e:
        logger.warning(f"Could not save the approval to {path}: {e}")


def bypass_allowed() -> bool:
    """False when the allow_bypass setting (normally managed) forbids bypass mode."""
    from joshu.core.config import get_config_manager

    return bool(get_config_manager().get("allow_bypass", True))


def auto_mode_allowed() -> bool:
    """False when the allow_auto_mode setting (normally managed) forbids auto mode."""
    from joshu.core.config import get_config_manager

    return bool(get_config_manager().get("allow_auto_mode", True))


def managed_rules_only() -> bool:
    """True when managed settings say only the administrator's rules apply."""
    from joshu.core.config import get_config_manager

    return bool(get_config_manager().get("managed_rules_only", False))


class PermissionManager:
    """Decides whether a tool call may run."""

    def __init__(
        self,
        mode: PermissionMode = PermissionMode.DEFAULT,
        approver: Optional[Approver] = None,
        sandbox: bool = False,
        sandboxed_shell: bool = False,
        rules: Optional[PermissionRules] = None,
        approvals_file: Optional[Path] = None,
    ) -> None:
        """
        Args:
            mode: Permission mode
            approver: Callback that asks the user; None means non-interactive
                (anything that needs approval is denied)
            sandbox: Passed to the shell safety check (blocks all destructive commands)
            sandboxed_shell: Shell commands run in an OS sandbox (joshu.core.sandbox),
                so they don't need approval; commands flagged unsafe still do
            rules: Persistent allow/deny rules; defaults to the `permissions`
                setting
            approvals_file: Where "don't ask again in this project" answers are
                kept (project_approvals_file()); None offers only per-session ones
        """
        self.bypass_refused = False
        self.auto_refused = False
        self.mode = mode
        self.approver = approver
        self.sandbox = sandbox
        self.sandboxed_shell = sandboxed_shell
        if rules is None:
            from joshu.core.config import get_config_manager

            rules = PermissionRules.from_config(get_config_manager().get("permissions"))
        self.rules = rules
        self._always_allowed_tools: Set[str] = set()
        self._always_allowed_commands: Set[str] = set()
        if managed_rules_only():
            approvals_file = None  # saved answers are the user's rules too
        self.approvals_file = approvals_file
        if approvals_file is not None:
            saved = _read_approvals(approvals_file)
            self._always_allowed_tools.update(saved["tools"])
            self._always_allowed_commands.update(saved["commands"])
        # Auto mode: decides an action that would ask (joshu.core.auto_mode);
        # set by the agent, which knows the request and has a model
        self.reviewer: Optional[Callable[[str, Dict[str, Any]], Any]] = None

    @property
    def mode(self) -> PermissionMode:
        return self._mode

    @mode.setter
    def mode(self, value: PermissionMode) -> None:
        # allow_bypass: false (managed settings) rules bypass out everywhere
        if value == PermissionMode.BYPASS and not bypass_allowed():
            logger.warning("Bypass mode is turned off by your administrator; using default")
            self.bypass_refused = True
            value = PermissionMode.DEFAULT
        if value == PermissionMode.AUTO and not auto_mode_allowed():
            logger.warning("Auto mode is turned off by your administrator; using default")
            self.auto_refused = True
            value = PermissionMode.DEFAULT
        self._mode = value

    def check(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_approval: bool,
        hook_permission: Optional[str] = None,
        hook_reason: Optional[str] = None,
    ) -> PermissionDecision:
        """
        Check (and if needed ask about) one tool call. `hook_permission` is a
        before_tool hook's answer: "ask" asks like an ask rule, "allow" skips
        the prompt (deny rules, plan mode and unsafe commands still apply).
        """
        decision = self._check(
            tool_name, arguments, requires_approval, hook_permission, hook_reason
        )
        from joshu.core.telemetry import get_telemetry

        exporter = get_telemetry()
        if exporter is not None:
            exporter.permission(tool_name, decision.allowed)
        return decision

    def _check(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        requires_approval: bool,
        hook_permission: Optional[str] = None,
        hook_reason: Optional[str] = None,
    ) -> PermissionDecision:
        # Saving a memory changes what every later session is told: an edit
        memory_write = is_memory_write(tool_name, arguments)
        if memory_write:
            requires_approval = True
        denied_by = self.rules.denies(tool_name, arguments)
        if denied_by is not None:
            return PermissionDecision(False, f"Blocked by the permission rule '{denied_by}'.")
        if tool_name == SHELL_TOOL:
            # A required sandbox is missing: refuse without asking
            from joshu.tools.shell_tool import get_shell_config

            refusal = get_shell_config().refusal
            if refusal:
                return PermissionDecision(False, refusal)

        # Protected files (.env, keys, ...) always need an explicit yes, in every mode
        from joshu.core.secrets import sensitive_reason

        secret = sensitive_reason(tool_name, arguments)
        if secret is not None:
            if (
                self.rules.allows(tool_name, arguments) is not None
                and self.rules.asks(tool_name, arguments) is None
            ):
                return PermissionDecision(True)
            return self._ask(tool_name, arguments, secret, allow_always=False)

        warning = None
        if tool_name == SHELL_TOOL:
            command = str(arguments.get("command", ""))
            report = assess_command_safety(command, self.sandbox)
            if not report.safe:
                warning = "; ".join(report.reasons) or f"flagged as {report.danger_level}"

        # An ask rule beats allow rules, saved answers and modes (but not bypass);
        # plan mode still refuses what it doesn't allow
        asked_by = self.rules.asks(tool_name, arguments)
        if (
            hook_permission == "ask"
            and warning is None
            and (
                self.mode != PermissionMode.PLAN
                or allowed_in_plan_mode(tool_name, requires_approval)
            )
        ):
            return self._ask(
                tool_name,
                arguments,
                f"a hook asks to confirm: {hook_reason}"
                if hook_reason
                else "a hook asks to confirm",
                allow_always=False,
            )
        if (
            asked_by is not None
            and warning is None
            and self.mode != PermissionMode.BYPASS
            and (
                self.mode != PermissionMode.PLAN
                or allowed_in_plan_mode(tool_name, requires_approval)
            )
        ):
            return self._ask(
                tool_name,
                arguments,
                f"the permission rule 'ask {asked_by}' says to ask first",
                allow_always=False,
            )

        if self.mode == PermissionMode.PLAN:
            if allowed_in_plan_mode(tool_name, requires_approval):
                return PermissionDecision(True)
            return PermissionDecision(
                False,
                "Plan mode is read-only: this tool is not allowed. "
                "Describe the change in your plan instead.",
            )

        # Git runs hooks and config commands from .git: writing there is running code
        if tool_name in EDIT_TOOLS and any(
            _inside_git_dir(path) for path in edit_paths(tool_name, arguments)
        ):
            warning = "the edit is inside .git, where hooks and config can make git run commands"

        # Unsafe shell commands always need an explicit yes, whatever the mode
        if warning is not None:
            return self._ask(tool_name, arguments, warning, allow_always=False)

        if hook_permission == "allow":
            return PermissionDecision(True)

        if self.mode == PermissionMode.BYPASS:
            return PermissionDecision(True)

        if tool_name == SHELL_TOOL and self.sandboxed_shell:
            return PermissionDecision(True)

        if tool_name == SHELL_TOOL and _read_only_in_project(arguments):
            return PermissionDecision(True)

        if self.mode in (PermissionMode.ACCEPT_EDITS, PermissionMode.AUTO) and (
            tool_name in EDIT_TOOLS or memory_write
        ):
            return PermissionDecision(True)

        if not requires_approval:
            return PermissionDecision(True)

        if self.rules.allows(tool_name, arguments) is not None:
            return PermissionDecision(True)

        if self._is_always_allowed(tool_name, arguments):
            return PermissionDecision(True)

        if self.mode == PermissionMode.AUTO and self.reviewer is not None:
            return self._auto_review(tool_name, arguments)

        return self._ask(tool_name, arguments, None, allow_always=True)

    def _auto_review(self, tool_name: str, arguments: Dict[str, Any]) -> PermissionDecision:
        """Auto mode: run what the reviewer allows; ask about (or refuse) the rest."""
        review = self.reviewer(tool_name, arguments) if self.reviewer else None
        if review is not None and review.allowed:
            return PermissionDecision(True)
        reason = review.reason if review is not None else "the review gave no answer"
        if self.approver is None:
            return PermissionDecision(
                False, f"Auto mode blocked this: {reason} Do it another way, or ask the user."
            )
        return self._ask(tool_name, arguments, f"Auto mode: {reason}", allow_always=True)

    def _ask(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        warning: Optional[str],
        allow_always: bool,
    ) -> PermissionDecision:
        if self.approver is None:
            reason = (
                f"'{tool_name}' requires approval and no one is available to approve it. "
                "Re-run with --permission-mode accept_edits or bypass to allow it."
            )
            if warning:
                reason = f"Command blocked by safety check: {warning}"
            return PermissionDecision(False, reason)

        request = ApprovalRequest(
            tool_name=tool_name,
            arguments=arguments,
            preview=build_preview(tool_name, arguments),
            warning=warning,
        )
        from joshu.hooks.dispatcher import (
            dispatch_notification,
            dispatch_permission_request,
        )

        # A permission_request hook can answer before the user is asked
        hook = dispatch_permission_request("", tool_name, arguments, warning)
        if hook.should_block:
            message = (hook.response.message if hook.response else None) or "no reason given"
            return PermissionDecision(False, f"Denied by a permission_request hook: {message}")
        if hook.response is not None and hook.response.permission == "allow":
            return PermissionDecision(True)

        dispatch_notification(
            "", f"Joshu needs your approval to run {tool_name}", {"tool_name": tool_name}
        )
        choice = self.approver(request)

        if choice == ApprovalChoice.NO:
            reason = "The user denied this tool call."
            if request.feedback:
                reason += f" They said: {request.feedback}"
            return PermissionDecision(False, reason)

        if choice in (ApprovalChoice.ALWAYS, ApprovalChoice.ALWAYS_PROJECT) and allow_always:
            self._remember(tool_name, arguments, save=choice == ApprovalChoice.ALWAYS_PROJECT)

        return PermissionDecision(True)

    def _remember(self, tool_name: str, arguments: Dict[str, Any], save: bool = False) -> None:
        if tool_name == SHELL_TOOL:
            key = command_key(str(arguments.get("command", "")))
            if not key:
                return
            self._always_allowed_commands.add(key)
            entry = ("commands", key)
        else:
            self._always_allowed_tools.add(tool_name)
            entry = ("tools", tool_name)
        if save and self.approvals_file is not None:
            _save_approval(self.approvals_file, *entry)

    def saved_approvals(self) -> Dict[str, List[str]]:
        """The answers saved for this project (shown by /permissions)."""
        if self.approvals_file is None:
            return {"tools": [], "commands": []}
        return _read_approvals(self.approvals_file)

    def forget_saved_approvals(self) -> None:
        """Delete this project's saved answers (they stop applying now)."""
        saved = self.saved_approvals()
        self._always_allowed_tools.difference_update(saved["tools"])
        self._always_allowed_commands.difference_update(saved["commands"])
        if self.approvals_file is not None and self.approvals_file.exists():
            self.approvals_file.unlink()

    def _is_always_allowed(self, tool_name: str, arguments: Dict[str, Any]) -> bool:
        if tool_name == SHELL_TOOL:
            key = command_key(str(arguments.get("command", "")))
            return bool(key) and key in self._always_allowed_commands
        return tool_name in self._always_allowed_tools


_INTERPRETERS = SHELL_INTERPRETERS
_program = program_name


def command_key(command: str) -> str:
    """
    Key used for "always allow" on shell commands: the program plus its
    subcommand, e.g. "git status", "npm test", "pytest".

    Commands chained with ;, &&, || or | never get a key, so approving
    "git status" can't silently approve "git status && rm -rf build".
    """
    if any(sep in command for sep in (";", "&", "|", "`", "$(", ">", "<", "\n")):
        return ""
    tokens = command.split()
    if not tokens:
        return ""
    # An interpreter runs whatever it is given: approving "python foo.py"
    # must not approve "python -c ..."
    if is_shell_interpreter(tokens[0]):
        return " ".join(tokens)
    if len(tokens) > 1 and not tokens[1].startswith("-") and not _looks_like_path(tokens[1]):
        return f"{tokens[0]} {tokens[1]}"
    return tokens[0]


def _inside_git_dir(path: str) -> bool:
    return ".git" in re.split(r"[/\\]", path)


def _read_only_in_project(arguments: Dict[str, Any]) -> bool:
    """A read-only command whose directory and paths stay inside the project."""
    from joshu.tools.filesystem_tools import get_workspace_root

    root = get_workspace_root().resolve()
    cwd = root
    if arguments.get("working_directory"):
        try:
            cwd = (root / str(arguments["working_directory"])).expanduser().resolve()
        except (OSError, ValueError):
            return False
        if cwd != root and root not in cwd.parents:
            return False
    return is_read_only_command(str(arguments.get("command", "")), cwd, project=root)


def _looks_like_path(token: str) -> bool:
    """A file or directory argument rather than a subcommand ("src/x.py", "C:\\tmp", "a.txt")."""
    return token[:1] in ("'", '"', "~", ".") or any(c in token for c in "/\\:.*")


# Shell commands that only read: they run without asking when they aren't
# chained or redirected and stay inside the project (see is_read_only_command)
READ_ONLY_COMMANDS = {
    "ls",
    "dir",
    "cat",
    "type",
    "head",
    "tail",
    "wc",
    "pwd",
    "tree",
    "where",
    "which",
    "rg",
    "grep",
    "findstr",
    "file",
    "stat",
    "du",
    "df",
}
READ_ONLY_SUBCOMMANDS = {
    "git": {"status", "diff", "log", "show", "branch", "blame", "rev-parse", "ls-files"},
}


_GIT_BRANCH_LIST_OPTIONS = {"-a", "-r", "-v", "-vv", "--all", "--list", "--show-current"}


def is_read_only_command(
    command: str, root: Optional[Path] = None, project: Optional[Path] = None
) -> bool:
    """
    True for a single read-only command (`dir src`, `git diff`, `rg TODO`)
    run in `root` whose path arguments stay inside `project` (default: `root`).
    """
    if any(sep in command for sep in (";", "&", "|", "`", "$(", ">", "<", "\n", "%")):
        return False
    try:
        tokens = shlex.split(command, posix=os.name != "nt")
    except ValueError:
        return False
    if not tokens:
        return False
    program = program_name(tokens[0], suffixes=(".exe",))
    if program in READ_ONLY_SUBCOMMANDS:
        if len(tokens) < 2 or tokens[1] not in READ_ONLY_SUBCOMMANDS[program]:
            return False
        if program == "git" and any(t.startswith("--output") for t in tokens):
            return False
        if tokens[1] == "branch" and not set(tokens[2:]) <= _GIT_BRANCH_LIST_OPTIONS:
            return False  # -d, -m, ... change branches
    elif program == "rg" and any(t.startswith("--pre") for t in tokens):
        return False  # --pre runs a program on each file
    elif program not in READ_ONLY_COMMANDS:
        return False
    base = (root or Path.cwd()).resolve()
    inside = (project or base).resolve()
    for token in tokens[1:]:
        if token.startswith("-") or (token.startswith("/") and os.name == "nt" and len(token) <= 3):
            continue  # an option (or a Windows switch like /s)
        if not _looks_like_path(token) and not token.startswith(".."):
            continue
        try:
            target = (base / token.strip("\"'")).expanduser().resolve()
        except (OSError, ValueError):
            return False
        if target != inside and inside not in target.parents:
            return False
    return True
