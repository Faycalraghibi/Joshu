"""Persistent permission rules and tool/argument matching."""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set

logger = logging.getLogger(__name__)

# Tools that never change files or run commands
READ_ONLY_TOOLS: Set[str] = {
    "read_file",
    "list_directory",
    "glob",
    "search_file_content",
    "web_search",
    "write_todos",
    "task",
    "ask_user",
}

EDIT_TOOLS: Set[str] = {
    "replace",
    "write_file",
    "multi_edit",
    "notebook_edit",
    "delete_file",
    "apply_patch",
}
PATCH_TOOL = "apply_patch"
SHELL_TOOL = "run_shell_command"


def edit_paths(tool_name: str, arguments: Dict[str, Any]) -> List[str]:
    """The paths an edit tool call changes (apply_patch: every file in its patch)."""
    if tool_name == PATCH_TOOL:
        from joshu.tools.apply_patch import patch_paths

        return patch_paths(str(arguments.get("patch", "")))
    return [str(arguments.get("path", ""))]


# Argument a rule's pattern is matched against, per tool
_RULE_SUBJECT = {
    SHELL_TOOL: "command",
    "read_file": "path",
    "write_file": "path",
    "replace": "path",
    "multi_edit": "path",
    "notebook_edit": "path",
    "delete_file": "path",
    "list_directory": "path",
    PATCH_TOOL: "path",  # matched against each file of the patch
    "web_fetch": "url",
}
_RULE_PATTERN = re.compile(r"^\s*([A-Za-z0-9_.*?-]+)\s*(?:\((.*)\))?\s*$")


def tool_rule_names(tool_name: str) -> List[str]:
    """
    The names a rule's tool part can match for this tool: its own, and for an
    MCP tool mcp__<server>__<tool> (the server's own tool name), so rules can
    name a server's tools whatever Joshu registered them as.
    """
    names = [tool_name]
    from joshu.core.tool_registry import ToolRegistry

    spec = ToolRegistry().get_tool(tool_name)
    definition = getattr(getattr(spec, "function", None), "definition", None)
    server = getattr(definition, "server_name", None)
    if server and getattr(definition, "name", None):
        names.append(f"mcp__{server}__{definition.name}")
    return names


@dataclass
class PermissionRule:
    """
    `tool` or `tool(pattern)`; the pattern is a glob over the tool's main
    argument. The tool part may be a glob too (`read_*`, `mcp__github__*`).
    """

    tool: str
    pattern: Optional[str] = None

    @classmethod
    def parse(cls, text: str) -> "PermissionRule":
        match = _RULE_PATTERN.match(text or "")
        if not match:
            raise ValueError(f"Invalid permission rule '{text}': use tool or tool(pattern)")
        pattern = match.group(2)
        return cls(match.group(1), pattern.strip() if pattern is not None else None)

    def matches(self, tool_name: str, arguments: Dict[str, Any]) -> bool:
        if tool_name != self.tool and not self._names_tool(tool_name):
            return False
        if self.pattern is None:
            return True
        key = _RULE_SUBJECT.get(tool_name)
        subject = str(arguments.get(key, "")) if key else json.dumps(arguments, sort_keys=True)
        if key == "path":
            subject = subject.replace("\\", "/")
        if tool_name == "web_fetch" and "://" in self.pattern:
            return _url_matches(subject, self.pattern)
        return fnmatch.fnmatchcase(subject, self.pattern)

    def _names_tool(self, tool_name: str) -> bool:
        wildcard = any(c in self.tool for c in "*?")
        if not wildcard and not self.tool.startswith("mcp__"):
            return False
        return any(
            fnmatch.fnmatchcase(name, self.tool) if wildcard else name == self.tool
            for name in tool_rule_names(tool_name)
        )

    def __str__(self) -> str:
        return self.tool if self.pattern is None else f"{self.tool}({self.pattern})"


def _url_matches(url: str, pattern: str) -> bool:
    """
    A URL against a pattern like https://*.github.com/*: the host is matched
    on its own, so the wildcard can't reach into the path or query
    (https://evil.com/.github.com/x doesn't match).
    """
    from urllib.parse import urlsplit

    target, wanted = urlsplit(url), urlsplit(pattern)
    if wanted.scheme and not fnmatch.fnmatchcase(target.scheme.lower(), wanted.scheme.lower()):
        return False
    if not fnmatch.fnmatchcase((target.hostname or "").lower(), (wanted.hostname or "").lower()):
        return False
    if wanted.port is not None and target.port != wanted.port:
        return False
    rest = target.path + (f"?{target.query}" if target.query else "")
    wanted_rest = wanted.path + (f"?{wanted.query}" if wanted.query else "")
    return fnmatch.fnmatchcase(rest or "/", wanted_rest or "/*")


@dataclass
class PermissionRules:
    """
    Persistent rules (the `permissions` setting): deny blocks, ask always asks
    (in every mode but bypass), allow runs without asking.
    """

    allow: List[PermissionRule] = field(default_factory=list)
    deny: List[PermissionRule] = field(default_factory=list)
    ask: List[PermissionRule] = field(default_factory=list)

    @classmethod
    def from_config(cls, data: Optional[Dict[str, Any]]) -> "PermissionRules":
        data = data or {}
        rules = cls()
        for name in ("allow", "deny", "ask"):
            for text in data.get(name) or []:
                try:
                    getattr(rules, name).append(PermissionRule.parse(str(text)))
                except ValueError as e:
                    logger.warning(str(e))
        return rules

    def denies(self, tool_name: str, arguments: Dict[str, Any]) -> Optional[PermissionRule]:
        """
        The first deny rule matching the call, or any part of a chained shell
        command. A patch is denied when any of its files is, by an apply_patch
        or a write_file rule.
        """
        names = [tool_name, "write_file"] if tool_name == PATCH_TOOL else [tool_name]
        for args in [arguments, *_command_part_arguments(tool_name, arguments)]:
            for name in names:
                rule = next((r for r in self.deny if r.matches(name, args)), None)
                if rule is not None:
                    return rule
        return None

    def asks(self, tool_name: str, arguments: Dict[str, Any]) -> Optional[PermissionRule]:
        """
        The first ask rule matching the call, or any part of a chained shell
        command. A patch asks when any of its files is matched by an apply_patch
        or a write_file rule.
        """
        names = [tool_name, "write_file"] if tool_name == PATCH_TOOL else [tool_name]
        for args in [arguments, *_command_part_arguments(tool_name, arguments)]:
            for name in names:
                rule = next((r for r in self.ask if r.matches(name, args)), None)
                if rule is not None:
                    return rule
        return None

    def allows(self, tool_name: str, arguments: Dict[str, Any]) -> Optional[PermissionRule]:
        """
        The allow rule covering the call. A chained shell command ("npm test &&
        curl ...") is covered only when every part is, so a rule like
        run_shell_command(npm test*) can't approve what is chained after it.
        """
        parts = _command_part_arguments(tool_name, arguments)
        if len(parts) <= 1 and tool_name != PATCH_TOOL:
            return next((r for r in self.allow if r.matches(tool_name, arguments)), None)
        found = None
        for args in parts:
            rule = next((r for r in self.allow if r.matches(tool_name, args)), None)
            if rule is None:
                return None
            found = found or rule
        return found


def _command_part_arguments(tool_name: str, arguments: Dict[str, Any]) -> List[Dict[str, Any]]:
    """
    For a shell call, the arguments of each part of its command run
    separately; for apply_patch, {"path": ...} for each file of the patch.
    """
    if tool_name == PATCH_TOOL:
        return [{"path": path} for path in edit_paths(tool_name, arguments)]
    if tool_name != SHELL_TOOL:
        return []
    from joshu.core.safety import command_parts

    parts = command_parts(str(arguments.get("command", "")))
    return [{**arguments, "command": part} for part in parts]
