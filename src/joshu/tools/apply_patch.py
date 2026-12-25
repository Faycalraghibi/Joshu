"""
apply_patch: edit several files in one call with the Codex patch format.

    *** Begin Patch
    *** Add File: path/new.py
    +line
    *** Update File: path/old.py
    *** Move to: path/renamed.py        (optional)
    @@ def f():                         (optional context to find the hunk)
     unchanged line
    -removed line
    +added line
    *** Delete File: path/gone.py
    *** End Patch

Every change is checked before anything is written: if one hunk doesn't
match, no file changes. Hunks match exactly, or else ignoring trailing
whitespace. Files keep their line endings.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from joshu.core.secrets import REDACTION_ERROR, adds_redaction_marker
from joshu.core.tool_registry import register_tool
from joshu.tools.text_edit import generate_diff
from joshu.tools.workspace import resolve_path

logger = logging.getLogger(__name__)

BEGIN, END = "*** Begin Patch", "*** End Patch"
ADD, UPDATE, DELETE, MOVE = (
    "*** Add File: ",
    "*** Update File: ",
    "*** Delete File: ",
    "*** Move to: ",
)
END_OF_FILE = "*** End of File"


class PatchError(ValueError):
    """The patch is malformed or doesn't apply."""


@dataclass
class Hunk:
    context: str = ""  # the text after @@, if any
    old: List[str] = field(default_factory=list)
    new: List[str] = field(default_factory=list)


@dataclass
class FileChange:
    kind: str  # add, update, delete
    path: str
    move_to: Optional[str] = None
    lines: List[str] = field(default_factory=list)  # add: the new file
    hunks: List[Hunk] = field(default_factory=list)


def parse_patch(text: str) -> List[FileChange]:
    lines = text.replace("\r\n", "\n").strip("\n").split("\n")
    try:
        start = next(i for i, line in enumerate(lines) if line.strip() == BEGIN)
        end = max(i for i, line in enumerate(lines) if line.strip() == END)
    except (StopIteration, ValueError):
        raise PatchError(f"The patch must start with '{BEGIN}' and end with '{END}'.")
    changes: List[FileChange] = []
    current: Optional[FileChange] = None
    for number, line in enumerate(lines[start + 1 : end], start=start + 2):
        if line.startswith(ADD):
            current = FileChange("add", line[len(ADD) :].strip())
            changes.append(current)
        elif line.startswith(UPDATE):
            current = FileChange("update", line[len(UPDATE) :].strip())
            changes.append(current)
        elif line.startswith(DELETE):
            current = FileChange("delete", line[len(DELETE) :].strip())
            changes.append(current)
        elif line.startswith(MOVE) and current is not None and current.kind == "update":
            current.move_to = line[len(MOVE) :].strip()
        elif line.strip() == END_OF_FILE:
            continue
        elif current is None:
            if line.strip():
                raise PatchError(f"Line {number}: expected a file header, got {line!r}.")
        elif current.kind == "add":
            if not line.startswith("+"):
                raise PatchError(f"Line {number}: lines of an added file start with '+'.")
            current.lines.append(line[1:])
        elif current.kind == "delete":
            if line.strip():
                raise PatchError(f"Line {number}: a deleted file has no content lines.")
        else:
            if line.startswith("@@"):
                current.hunks.append(Hunk(context=line[2:].strip()))
                continue
            if not current.hunks:
                current.hunks.append(Hunk())
            hunk = current.hunks[-1]
            if line.startswith("-"):
                hunk.old.append(line[1:])
            elif line.startswith("+"):
                hunk.new.append(line[1:])
            elif line.startswith(" ") or line == "":
                hunk.old.append(line[1:])
                hunk.new.append(line[1:])
            else:
                raise PatchError(
                    f"Line {number}: hunk lines start with ' ', '-' or '+', got {line!r}."
                )
    if not changes:
        raise PatchError("The patch changes no files.")
    for change in changes:
        if not change.path:
            raise PatchError("A file header has no path.")
        if change.kind == "update" and not change.hunks and not change.move_to:
            raise PatchError(f"Update of {change.path} has no changes.")
    return changes


def patch_paths(text: str) -> List[str]:
    """Every path a patch touches (moves count twice); [] if it can't be parsed."""
    try:
        changes = parse_patch(text)
    except PatchError:
        return []
    paths: List[str] = []
    for change in changes:
        paths.append(change.path)
        if change.move_to:
            paths.append(change.move_to)
    return paths


def _find(lines: List[str], wanted: List[str], start: int) -> int:
    """Index where `wanted` occurs in `lines` from `start` (exact, then rstrip), or -1."""
    if not wanted:
        return start
    size = len(wanted)
    for compare in (lambda a, b: a == b, lambda a, b: a.rstrip() == b.rstrip()):
        for i in range(start, len(lines) - size + 1):
            if all(compare(lines[i + j], wanted[j]) for j in range(size)):
                return i
    return -1


def _apply_hunks(path: str, text: str, hunks: List[Hunk]) -> str:
    newline = "\r\n" if "\r\n" in text else "\n"
    ends_with_newline = text.endswith(("\n", "\r\n")) or not text
    lines = text.replace("\r\n", "\n").split("\n")
    if ends_with_newline and lines and lines[-1] == "":
        lines.pop()
    position = 0
    for number, hunk in enumerate(hunks, start=1):
        if hunk.context:
            found = _find(lines, [hunk.context], position)
            if found == -1:
                raise PatchError(f"{path}: hunk {number}: context '@@ {hunk.context}' not found.")
            position = found + 1 if hunk.old[:1] != [hunk.context] else found
        at = _find(lines, hunk.old, position)
        if at == -1:
            shown = "\n".join(hunk.old[:5])
            raise PatchError(
                f"{path}: hunk {number} doesn't match the file. Lines expected:\n{shown}\n"
                "Read the file again and resend the patch."
            )
        lines[at : at + len(hunk.old)] = hunk.new
        position = at + len(hunk.new)
    result = newline.join(lines)
    return result + newline if ends_with_newline and lines else result


def _plan(changes: List[FileChange]) -> List[Tuple[str, Path, Optional[str], Optional[str]]]:
    """(label, path, old text or None, new text or None) for every file, checked."""
    plan: List[Tuple[str, Path, Optional[str], Optional[str]]] = []
    for change in changes:
        target = resolve_path(change.path)
        if change.kind == "add":
            if target.exists():
                raise PatchError(f"{change.path} already exists: use Update File.")
            body = "\n".join(change.lines)
            plan.append((change.path, target, None, body + "\n" if change.lines else ""))
            continue
        if not target.is_file():
            raise PatchError(f"File not found: {change.path}")
        old = target.read_bytes().decode("utf-8")
        if change.kind == "delete":
            plan.append((change.path, target, old, None))
            continue
        new = _apply_hunks(change.path, old, change.hunks)
        if adds_redaction_marker(old, new):
            raise PatchError(f"{change.path}: {REDACTION_ERROR}")
        if change.move_to:
            destination = resolve_path(change.move_to)
            if destination.exists() and destination != target:
                raise PatchError(f"{change.move_to} already exists.")
            plan.append((change.path, target, old, None))
            plan.append((change.move_to, destination, None, new))
        else:
            plan.append((change.path, target, old, new))
    return plan


def preview_patch(patch: str) -> str:
    """What the patch would change, as diffs (nothing is written); the patch if it doesn't apply."""
    try:
        plan = _plan(parse_patch(patch))
    except (PatchError, ValueError, UnicodeDecodeError) as e:
        return f"{patch}\n\n(The patch doesn't apply: {e})"
    parts = []
    for label, _path, old, new in plan:
        if new is None:
            parts.append(f"Delete {label}")
        else:
            before = (old or "").replace("\r\n", "\n")
            parts.append(generate_diff(before, new.replace("\r\n", "\n"), label))
    return "\n".join(parts)


@register_tool(
    name="apply_patch",
    description="Edit, add, delete or move several files in one call with a patch in this "
    "format:\n*** Begin Patch\n*** Update File: path\n@@ optional line near the change\n"
    " context line\n-removed line\n+added line\n*** Add File: path\n+new file line\n"
    "*** Delete File: path\n*** End Patch\n"
    "Give a few unchanged context lines around each change. If any hunk doesn't match, "
    "nothing is changed. The user may be asked to approve.",
    parameters={
        "type": "object",
        "properties": {
            "patch": {"type": "string", "description": "The whole patch, Begin to End"},
        },
        "required": ["patch"],
    },
    enabled=True,
    requires_approval=True,
)
def apply_patch_tool(patch: str) -> Dict[str, Any]:
    try:
        changes = parse_patch(patch)
        plan = _plan(changes)
    except (PatchError, ValueError) as e:
        return {"success": False, "error": f"{e} No file was changed."}
    except UnicodeDecodeError as e:
        return {"success": False, "error": f"Not a UTF-8 text file: {e}. No file was changed."}

    written: List[str] = []
    diffs: List[str] = []
    try:
        for label, path, old, new in plan:
            if new is None:
                path.unlink()
                diffs.append(f"Deleted {label}")
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(new.encode("utf-8"))
                diffs.append(
                    generate_diff(
                        (old or "").replace("\r\n", "\n"), new.replace("\r\n", "\n"), label
                    )
                )
            written.append(label)
    except OSError as e:
        logger.error(f"apply_patch failed after {written}: {e}")
        return {
            "success": False,
            "error": f"Writing failed ({e}) after changing: {', '.join(written) or 'nothing'}. "
            "/undo restores the files changed so far.",
        }
    return {
        "success": True,
        "files": written,
        "diff": "\n".join(diffs),
        "message": f"Patched {len(written)} file(s): {', '.join(written)}",
    }
