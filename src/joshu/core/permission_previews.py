"""Human-readable approval previews for tool calls."""

from __future__ import annotations

import logging
from typing import Any, Dict

from joshu.core.permission_rules import PATCH_TOOL, SHELL_TOOL

logger = logging.getLogger(__name__)


def build_preview(tool_name: str, arguments: Dict[str, Any]) -> str:
    """Human-readable preview of what a tool call will do."""
    try:
        if tool_name == "replace":
            return _replace_preview(arguments)
        if tool_name == "multi_edit":
            return _multi_edit_preview(arguments)
        if tool_name == "notebook_edit":
            return _notebook_preview(arguments)
        if tool_name == "write_file":
            return _write_preview(arguments)
        if tool_name == "delete_file":
            return f"Delete {arguments.get('path', '')}"
        if tool_name == PATCH_TOOL:
            return _patch_preview(arguments)
        if tool_name == SHELL_TOOL:
            preview = f"$ {arguments.get('command', '')}"
            if arguments.get("working_directory"):
                preview += f"\n(in {arguments['working_directory']})"
            return preview
    except Exception as e:
        logger.debug(f"Preview failed for {tool_name}: {e}")

    lines = [f"{key}: {_short(value)}" for key, value in arguments.items()]
    return "\n".join(lines) if lines else "(no arguments)"


def _patch_preview(arguments: Dict[str, Any]) -> str:
    from joshu.tools.apply_patch import preview_patch

    return preview_patch(str(arguments.get("patch", "")))


def _multi_edit_preview(arguments: Dict[str, Any]) -> str:
    from joshu.tools.edit_tools import apply_edits
    from joshu.tools.filesystem_tools import generate_diff, resolve_path

    resolved = resolve_path(str(arguments.get("path", "")))
    content = resolved.read_bytes().decode("utf-8")
    try:
        updated = apply_edits(content, list(arguments.get("edits") or []))
    except ValueError as e:
        return f"(the edits can't be applied: {e})"
    return generate_diff(
        content.replace("\r\n", "\n"), updated.replace("\r\n", "\n"), resolved.name
    )


def _notebook_preview(arguments: Dict[str, Any]) -> str:
    mode = arguments.get("edit_mode") or "replace"
    where = arguments.get("cell_id") or arguments.get("cell_index")
    lines = [f"{mode} cell {where if where is not None else '(start)'} in {arguments.get('path')}"]
    if mode != "delete":
        lines += ["", str(arguments.get("new_source", ""))[:2000]]
    return "\n".join(lines)


def _replace_preview(arguments: Dict[str, Any]) -> str:
    from joshu.tools.filesystem_tools import (
        generate_diff,
        resolve_path,
        tolerant_replace,
    )

    path = str(arguments.get("path", ""))
    resolved = resolve_path(path)
    content = resolved.read_text(encoding="utf-8")
    old = str(arguments.get("old_string", ""))
    new = str(arguments.get("new_string", ""))
    if old not in content:
        # The tool also applies an edit that differs only in whitespace:
        # show that diff rather than saying it will fail
        tolerant = None if arguments.get("all_occurrences") else tolerant_replace(content, old, new)
        if tolerant is not None:
            return generate_diff(content, tolerant[0], path) or "(no change)"
        return f"{path}: old_string not found (the tool will fail)"
    count = -1 if arguments.get("all_occurrences") else 1
    return generate_diff(content, content.replace(old, new, count), path) or "(no change)"


def _write_preview(arguments: Dict[str, Any]) -> str:
    from joshu.tools.filesystem_tools import generate_diff, resolve_path

    path = str(arguments.get("path", ""))
    resolved = resolve_path(path)
    new = str(arguments.get("content", ""))
    if resolved.exists():
        old = resolved.read_text(encoding="utf-8")
        return generate_diff(old, new, path) or "(no change)"
    line_count = new.count("\n") + (1 if new and not new.endswith("\n") else 0)
    head = "\n".join(f"+{line}" for line in new.splitlines()[:40])
    more = "\n..." if line_count > 40 else ""
    return f"New file {path} ({line_count} lines)\n{head}{more}"


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else repr(value)
    return text if len(text) <= limit else text[:limit] + "..."
