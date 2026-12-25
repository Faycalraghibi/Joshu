"""
Review edits in the editor, and the editor's context for the agent.

When the IDE server runs in this process and the VS Code companion is
connected, an edit that needs approval opens as a diff in the editor
(original against proposed) with Accept / Reject, instead of a prompt in the
terminal. Each file of the edit is one diff; rejecting any rejects the edit.
With no answer before the time limit, the diffs are withdrawn and the terminal
asks as usual.

ide_context_note gives the agent the editor's active file and selection at
the start of each request when they changed.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Tuple

from joshu.core.permissions import ApprovalChoice, ApprovalRequest

logger = logging.getLogger(__name__)

REVIEW_TIMEOUT = 600.0
REVIEWED_TOOLS = {"replace", "write_file", "multi_edit", "apply_patch"}
MAX_SELECTION_CHARS = 8000


def proposed_changes(tool_name: str, arguments: Dict[str, Any]) -> List[Tuple[str, str, str]]:
    """
    (path, current text, text after the edit) for each file an edit would
    change; [] when it can't be worked out (the terminal asks instead).
    """
    from joshu.tools.filesystem_tools import resolve_path

    try:
        if tool_name == "apply_patch":
            from joshu.tools.apply_patch import _plan, parse_patch

            changes = []
            for _label, path, old, new in _plan(parse_patch(str(arguments.get("patch", "")))):
                changes.append((str(path), old or "", new or ""))
            return changes
        path = resolve_path(str(arguments.get("path", "")))
        if tool_name == "write_file":
            old = path.read_text(encoding="utf-8") if path.is_file() else ""
            return [(str(path), old, str(arguments.get("content", "")))]
        if not path.is_file():
            return []
        old = path.read_bytes().decode("utf-8")
        if tool_name == "replace":
            before, after = (
                str(arguments.get("old_string", "")),
                str(arguments.get("new_string", "")),
            )
            old_norm = old.replace("\r\n", "\n")
            before_norm = before.replace("\r\n", "\n")
            after_norm = after.replace("\r\n", "\n")
            if not before_norm or before_norm not in old_norm:
                return []
            if arguments.get("all_occurrences"):
                return [(str(path), old_norm, old_norm.replace(before_norm, after_norm))]
            return [(str(path), old_norm, old_norm.replace(before_norm, after_norm, 1))]
        if tool_name == "multi_edit":
            from joshu.tools.edit_tools import apply_edits

            return [(str(path), old, apply_edits(old, list(arguments.get("edits") or [])))]
    except (ValueError, OSError, UnicodeDecodeError) as e:
        logger.debug(f"No IDE review for {tool_name}: {e}")
    return []


def ide_review_approver(
    fallback: Callable[[ApprovalRequest], Any],
    server: Any = None,
    notify: Callable[[str], Any] = lambda message: None,
    timeout: float = REVIEW_TIMEOUT,
) -> Callable[[ApprovalRequest], Any]:
    """An approver that sends edits to the editor when it is connected."""

    def approve(request: ApprovalRequest) -> Any:
        ide = server
        if ide is None:
            from joshu.ide.server import get_ide_server

            ide = get_ide_server()
        if (
            request.tool_name not in REVIEWED_TOOLS
            or request.warning
            or not ide.extension_connected()
        ):
            return fallback(request)
        changes = proposed_changes(request.tool_name, request.arguments)
        if not changes:
            return fallback(request)
        proposals = [
            ide.propose(path, old, new, f"Joshu: {request.tool_name}") for path, old, new in changes
        ]
        notify(f"Review the change in your editor ({len(proposals)} file(s))...")
        for proposal in proposals:
            status = ide.wait(proposal, timeout)
            if status == "rejected":
                for other in proposals:
                    ide.cancel(other)
                request.feedback = request.feedback or "The user rejected the change in the editor."
                return ApprovalChoice.NO
            if status != "accepted":
                for other in proposals:
                    ide.cancel(other)
                return fallback(request)
        return ApprovalChoice.YES

    return approve


def ide_context_note(server: Any = None) -> Callable[[], Optional[str]]:
    """A context provider for the agent: the editor's file and selection when they change."""
    last: Dict[str, Any] = {"key": None}

    def provide() -> Optional[str]:
        ide = server
        if ide is None:
            from joshu.ide.server import get_ide_server

            ide = get_ide_server()
        if not ide.extension_connected(within=600.0):
            return None
        context = ide.context
        selection = (context.selected_text or "")[:MAX_SELECTION_CHARS]
        key = (context.active_file, context.cursor_line, selection)
        if key == last["key"] or not context.active_file:
            return None
        last["key"] = key
        lines = [f"[Editor] The user has {context.active_file} open"]
        if context.cursor_line:
            lines[0] += f" (cursor at line {context.cursor_line})"
        if selection:
            lines.append("Selected text:\n```\n" + selection + "\n```")
        return "\n".join(lines)

    return provide
