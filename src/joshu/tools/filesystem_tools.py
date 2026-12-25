"""
File System Tools for Joshu CLI.

Provides controlled file system interaction within a workspace root.
These tools enable the agent to navigate, read, create, and modify files.

Workspace root management lives in `joshu.tools.workspace` and text-editing
helpers live in `joshu.tools.text_edit`; this module re-exports them for
backward compatibility.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
import stat as stat_module
import subprocess
import sys
import types
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Set

from joshu.core.secrets import REDACTION_ERROR, adds_redaction_marker
from joshu.core.tool_registry import register_tool
from joshu.tools import text_edit as _text_edit
from joshu.tools import workspace as _workspace

if TYPE_CHECKING:
    from joshu.tools.text_edit import _closest_match as _closest_match
    from joshu.tools.text_edit import _leading as _leading
    from joshu.tools.text_edit import _with_line_endings as _with_line_endings
    from joshu.tools.text_edit import closest_match as closest_match
    from joshu.tools.text_edit import detect_line_ending as detect_line_ending
    from joshu.tools.text_edit import generate_diff as generate_diff
    from joshu.tools.text_edit import tolerant_replace as tolerant_replace
    from joshu.tools.text_edit import with_line_endings as with_line_endings
    from joshu.tools.workspace import _context_root as _context_root
    from joshu.tools.workspace import _extra_dirs as _extra_dirs
    from joshu.tools.workspace import _matching_root as _matching_root
    from joshu.tools.workspace import _relative_to_root as _relative_to_root
    from joshu.tools.workspace import _workspace_root as _workspace_root
    from joshu.tools.workspace import add_workspace_dir as add_workspace_dir
    from joshu.tools.workspace import (
        configured_workspace_root as configured_workspace_root,
    )
    from joshu.tools.workspace import context_root as context_root
    from joshu.tools.workspace import get_workspace_root as get_workspace_root
    from joshu.tools.workspace import matching_root as matching_root
    from joshu.tools.workspace import relative_to_root as relative_to_root
    from joshu.tools.workspace import resolve_path as resolve_path
    from joshu.tools.workspace import set_workspace_root as set_workspace_root
    from joshu.tools.workspace import workspace as workspace
    from joshu.tools.workspace import workspace_dirs as workspace_dirs

logger = logging.getLogger(__name__)

# read_file without a line range returns at most this many characters (whole lines)
READ_MAX_CHARS = 40000


def gitignored(paths: List[Path]) -> Set[Path]:
    """
    The paths .gitignore excludes, with one git call for all of them (one
    process per path made listing a large folder slow). Empty outside a repo.
    """
    if not paths:
        return set()
    try:
        result = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],
            input="\0".join(str(p) for p in paths).encode("utf-8") + b"\0",
            capture_output=True,
            cwd=_workspace.get_workspace_root(),
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return set()
    if result.returncode not in (0, 1):
        return set()  # not a repository
    ignored = {name for name in result.stdout.decode("utf-8", "replace").split("\0") if name}
    return {p for p in paths if str(p) in ignored}


@dataclass
class FileEntry:
    """Represents a file or directory entry."""

    name: str
    path: str
    is_directory: bool
    size: int = 0
    modified_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "path": self.path,
            "is_directory": self.is_directory,
            "size": self.size,
            "modified_at": self.modified_at,
        }


# =============================================================================
# LIST DIRECTORY TOOL
# =============================================================================


@register_tool(
    name="list_directory",
    description="List a directory's files and subdirectories (respects .gitignore).",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Directory path to list (relative to workspace root)",
            },
            "ignore_patterns": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Glob patterns to ignore (e.g., ['*.pyc', '__pycache__'])",
            },
            "respect_gitignore": {
                "type": "boolean",
                "description": "Whether to respect .gitignore rules (default: true)",
            },
            "show_hidden": {
                "type": "boolean",
                "description": "Whether to show hidden files (default: false)",
            },
        },
        "required": ["path"],
    },
    enabled=True,
    requires_approval=False,
)
def list_directory_tool(
    path: str,
    ignore_patterns: Optional[List[str]] = None,
    respect_gitignore: bool = True,
    show_hidden: bool = False,
) -> Dict[str, Any]:
    """
    List contents of a directory.

    Args:
        path: Directory path relative to workspace
        ignore_patterns: Glob patterns to ignore
        respect_gitignore: Whether to respect .gitignore
        show_hidden: Whether to show hidden files

    Returns:
        Dictionary with directory contents
    """
    try:
        resolved = _workspace.resolve_path(path)

        if not resolved.exists():
            return {"success": False, "error": f"Directory not found: {path}"}

        if not resolved.is_dir():
            return {"success": False, "error": f"Not a directory: {path}"}

        entries = []
        ignore_patterns = ignore_patterns or []

        items = [
            item
            for item in sorted(resolved.iterdir())
            if (show_hidden or not item.name.startswith("."))
            and not any(fnmatch.fnmatch(item.name, pattern) for pattern in ignore_patterns)
        ]
        display_root = _workspace.matching_root(resolved)
        ignored = gitignored(items) if respect_gitignore else set()
        for item in items:
            if item in ignored:
                continue

            stat = item.stat()
            entry = FileEntry(
                name=item.name,
                path=_workspace.relative_to_root(item, display_root),
                is_directory=item.is_dir(),
                size=stat.st_size if item.is_file() else 0,
                modified_at=datetime.fromtimestamp(stat.st_mtime).isoformat(),
            )
            entries.append(entry.to_dict())

        return {
            "success": True,
            "path": path,
            "entries": entries,
            "total_entries": len(entries),
        }

    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error listing directory: {e}")
        return {"success": False, "error": f"Failed to list directory: {str(e)}"}


# =============================================================================
# READ FILE TOOL
# =============================================================================

# In read_file's answer for an image; the agent then attaches the image
IMAGE_ATTACHED = "It is attached after the tool results so you can see it."
PDF_MAX_PAGES = 20


def _page_range(pages: Optional[str], total: int) -> Optional[range]:
    """'3' or '21-40' as a 0-based range, at most PDF_MAX_PAGES long; None if invalid."""
    if not pages:
        return range(0, min(total, PDF_MAX_PAGES))
    match = re.fullmatch(r"\s*(\d+)\s*(?:-\s*(\d+))?\s*", str(pages))
    if not match:
        return None
    first = int(match.group(1))
    last = int(match.group(2) or first)
    if first < 1 or last < first or first > total:
        return None
    last = min(last, total, first + PDF_MAX_PAGES - 1)
    return range(first - 1, last)


def _read_pdf(resolved: Path, path: str, pages: Optional[str]) -> Dict[str, Any]:
    """A PDF's text, by page (needs the pypdf package)."""
    try:
        import pypdf
    except ImportError:
        pypdf = None
    if pypdf is None:
        return {
            "success": True,
            "path": path,
            "content": f"PDF ({resolved.stat().st_size} bytes): reading PDFs needs the pypdf "
            "package (pip install pypdf). Not shown.",
            "is_binary": True,
        }
    try:
        reader = pypdf.PdfReader(str(resolved))
        total = len(reader.pages)
        wanted = _page_range(pages, total)
        if wanted is None:
            return {"success": False, "error": f"Invalid pages '{pages}' (the PDF has {total})"}
        parts = [
            f"--- page {n + 1} ---\n{(reader.pages[n].extract_text() or '').strip()}"
            for n in wanted
        ]
    except Exception as e:
        return {"success": False, "error": f"Could not read the PDF {path}: {e}"}
    content = "\n\n".join(parts)
    if len(content) > READ_MAX_CHARS:
        content = content[:READ_MAX_CHARS] + "\n... (cut)"
    result: Dict[str, Any] = {
        "success": True,
        "path": path,
        "content": content,
        "is_binary": False,
        "pages": f"{wanted.start + 1}-{wanted.stop}",
        "total_pages": total,
    }
    if wanted.stop < total:
        result["note"] = (
            f"Pages {wanted.start + 1}-{wanted.stop} of {total}. Read more with "
            f"pages='{wanted.stop + 1}-{min(total, wanted.stop + PDF_MAX_PAGES)}'."
        )
    return result


@register_tool(
    name="read_file",
    description="Read a file (optionally a line range with start_line/end_line). Read a file "
    "before editing it. Images (png, jpg, gif, webp) are shown to you; PDFs are read as text, "
    "20 pages at a time (pages='21-40').",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "File path to read (relative to workspace root)",
            },
            "start_line": {
                "type": "integer",
                "description": "Starting line number (1-indexed, optional)",
            },
            "end_line": {
                "type": "integer",
                "description": "Ending line number (1-indexed, inclusive, optional)",
            },
            "encoding": {
                "type": "string",
                "description": "File encoding (default: utf-8)",
            },
            "pages": {
                "type": "string",
                "description": "PDF only: pages to read, e.g. '3' or '21-40' (at most 20)",
            },
        },
        "required": ["path"],
    },
    enabled=True,
    requires_approval=False,
)
def read_file_tool(
    path: str,
    start_line: Optional[int] = None,
    end_line: Optional[int] = None,
    encoding: str = "utf-8",
    pages: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Read content from a file.

    Args:
        path: File path relative to workspace
        start_line: Starting line (1-indexed)
        end_line: Ending line (1-indexed, inclusive)
        encoding: File encoding
        pages: PDF pages to read ("3", "21-40")

    Returns:
        Dictionary with file content. For an image, is_image is set and the
        agent attaches the image after the tool results (IMAGE_ATTACHED).
    """
    try:
        resolved = _workspace.resolve_path(path)

        if not resolved.exists():
            return {"success": False, "error": f"File not found: {path}"}

        if not resolved.is_file():
            return {"success": False, "error": f"Not a file: {path}"}

        from joshu.core import images

        suffix = resolved.suffix.lower()
        if suffix in images.IMAGE_TYPES:
            size = resolved.stat().st_size
            if size > images.MAX_IMAGE_BYTES:
                return {
                    "success": True,
                    "path": path,
                    "content": f"Image ({size} bytes): too large to show "
                    f"(the limit is {images.MAX_IMAGE_BYTES} bytes).",
                    "is_binary": True,
                }
            return {
                "success": True,
                "path": path,
                "content": f"Image ({size} bytes, {images.IMAGE_TYPES[suffix]}). {IMAGE_ATTACHED}",
                "is_binary": True,
                "is_image": True,
            }
        if suffix == ".pdf":
            return _read_pdf(resolved, path, pages)

        raw = resolved.read_bytes()
        # A binary file (a NUL byte near the start) is described, not dumped:
        # its base64 would fill the context and mean nothing to the model
        if b"\x00" in raw[:8192]:
            return {
                "success": True,
                "path": path,
                "content": f"Binary file ({len(raw)} bytes): not shown as text.",
                "is_binary": True,
                "size": len(raw),
            }
        note = None
        try:
            content = raw.decode(encoding)
        except UnicodeDecodeError:
            # Text in another encoding (Latin-1, cp1252, ...): readable all the same
            content = raw.decode(encoding, errors="replace")
            note = (
                "The file isn't valid UTF-8: characters that couldn't be decoded show as "
                "\ufffd. Edit it with care (or with a script that keeps its encoding)."
            )
        content = content.replace("\r\n", "\n")

        # Handle line range
        lines = content.splitlines()
        total_lines = len(lines)

        if start_line is not None or end_line is not None:
            start = (start_line or 1) - 1  # Convert to 0-indexed
            end = end_line or total_lines

            if start < 0 or start >= total_lines:
                return {"success": False, "error": f"Invalid start_line: {start_line}"}

            lines = lines[start:end]
            content = "\n".join(lines)
            if len(content) <= READ_MAX_CHARS:
                result = {
                    "success": True,
                    "path": path,
                    "content": content,
                    "is_binary": False,
                    "start_line": start + 1,
                    "end_line": min(end, total_lines),
                    "total_lines": total_lines,
                }
                if note:
                    result["note"] = note
                return result
        else:
            start = 0

        if len(content) > READ_MAX_CHARS:
            # Whole lines up to the limit, and how to read the rest
            shown, size = 0, 0
            for line in lines:
                if size + len(line) + 1 > READ_MAX_CHARS and shown:
                    break
                size += len(line) + 1
                shown += 1
            text = "\n".join(lines[:shown])
            cut_line = ""
            if len(text) > READ_MAX_CHARS:
                # One line longer than the limit (minified code, a data dump)
                text = text[:READ_MAX_CHARS]
                cut_line = f" Line {start + 1} is cut at {READ_MAX_CHARS} characters."
            first, last = start + 1, start + shown
            return {
                "success": True,
                "path": path,
                "content": text,
                "is_binary": False,
                "start_line": first,
                "end_line": last,
                "total_lines": total_lines,
                "note": f"Large file: showing lines {first}-{last} of {total_lines}.{cut_line} "
                f"Read more with start_line={last + 1}, or search_file_content to find what "
                "you need." + (f" {note}" if note else ""),
            }

        result = {
            "success": True,
            "path": path,
            "content": content,
            "is_binary": False,
            "total_lines": total_lines,
        }
        if note:
            result["note"] = note
        return result

    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error reading file: {e}")
        return {"success": False, "error": f"Failed to read file: {str(e)}"}


# =============================================================================
# WRITE FILE TOOL
# =============================================================================


@register_tool(
    name="write_file",
    description="Create a file or overwrite one completely. Prefer replace for changes to existing files. The user may be asked to approve.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "File path to write (relative to workspace root)",
            },
            "content": {
                "type": "string",
                "description": "Content to write to the file",
            },
            "encoding": {
                "type": "string",
                "description": "File encoding (default: utf-8)",
            },
        },
        "required": ["path", "content"],
    },
    enabled=True,
    requires_approval=True,  # Requires user confirmation
)
def write_file_tool(
    path: str,
    content: str,
    encoding: str = "utf-8",
) -> Dict[str, Any]:
    """
    Write content to a file.

    Args:
        path: File path relative to workspace
        content: Content to write
        encoding: File encoding

    Returns:
        Dictionary with write status and diff (if applicable)
    """
    try:
        resolved = _workspace.resolve_path(path)

        # Check if file exists and generate diff
        diff = None
        is_new = not resolved.exists()

        original = ""
        if not is_new:
            try:
                original = resolved.read_text(encoding=encoding)
                diff = _text_edit.generate_diff(original, content, resolved.name)
            except Exception:
                pass
        if adds_redaction_marker(original, content):
            return {"success": False, "error": REDACTION_ERROR}

        # Create parent directories
        resolved.parent.mkdir(parents=True, exist_ok=True)

        # Write the bytes as they are: write_text would turn every \n into \r\n
        # on Windows (and \r\n into \r\r\n). An existing file keeps its line
        # endings; a new one gets the content's.
        text = content
        if not is_new:
            eol = _text_edit.detect_line_ending(resolved.read_bytes())
            text = _text_edit.with_line_endings(content, eol)
        resolved.write_bytes(text.encode(encoding))

        result = {
            "success": True,
            "path": path,
            "is_new": is_new,
            "bytes_written": len(content.encode(encoding)),
            "message": f"{'Created' if is_new else 'Updated'} file: {path}",
        }

        if diff:
            result["diff"] = diff

        logger.info(f"Wrote file: {resolved}")
        return result

    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error writing file: {e}")
        return {"success": False, "error": f"Failed to write file: {str(e)}"}


# =============================================================================
# DELETE FILE TOOL
# =============================================================================


@register_tool(
    name="delete_file",
    description="Delete a file in the workspace (not a directory), e.g. one a task says to remove. Undoable with /rewind. The user may be asked to approve.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "File path to delete (relative to workspace root)",
            },
        },
        "required": ["path"],
    },
    enabled=True,
    requires_approval=True,
)
def delete_file_tool(path: str) -> Dict[str, Any]:
    """
    Delete one file inside the workspace. Directories are refused: removing a
    whole tree is left to a shell command the user approves.
    """
    try:
        resolved = _workspace.resolve_path(path)
        if resolved == _workspace.get_workspace_root().resolve():
            return {"success": False, "error": "Refusing to delete the workspace root"}
        if resolved.is_dir():
            return {
                "success": False,
                "error": f"{path} is a directory; delete_file removes single files",
            }
        if not resolved.exists():
            return {"success": False, "error": f"File not found: {path}"}
        resolved.unlink()
        logger.info(f"Deleted file: {resolved}")
        return {"success": True, "path": path, "message": f"Deleted file: {path}"}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error deleting file: {e}")
        return {"success": False, "error": f"Failed to delete file: {str(e)}"}


# =============================================================================
# GLOB (FIND FILES) TOOL
# =============================================================================


# Noise directories pruned when glob walks outside a git repository
_GLOB_PRUNE_DIRS = frozenset({".git", ".venv", ".joshuvenv", "node_modules", "__pycache__"})


def _compile_glob(pattern: str, case_sensitive: bool = True) -> re.Pattern[str]:
    """Translate a POSIX glob pattern (including `**`) into an anchored regex."""
    pat = pattern.replace("\\", "/")
    while pat.startswith("./"):
        pat = pat[2:]
    out: List[str] = [r"\A"]
    i, n = 0, len(pat)
    while i < n:
        ch = pat[i]
        if ch == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append(r"(?:[^/]+/)*")
                    i += 3
                    continue
                if i > 0 and pat[i - 1] == "/" and i + 2 == n:
                    out.append(r".*")
                    i += 2
                    continue
                out.append(r".*")
                i += 2
                continue
            out.append(r"[^/]*")
            i += 1
        elif ch == "?":
            out.append(r"[^/]")
            i += 1
        elif ch == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append(r"\[")
                i += 1
            else:
                stuff = pat[i + 1 : j].replace("\\", r"\\")
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                out.append(f"[{stuff}]")
                i = j + 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append(r"\Z")
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile("".join(out), flags)


def _git_ls_files(root: Path) -> Optional[List[str]]:
    """Tracked and untracked non-ignored files under `root`, or None outside a git repo."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "-co", "--exclude-standard", "-z"],
            capture_output=True,
            cwd=root,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None
    if result.returncode != 0:
        return None
    return [name for name in result.stdout.decode("utf-8", "replace").split("\0") if name]


def _walk_files(root: Path, pattern: str) -> List[str]:
    """Relative POSIX file paths under `root`, pruning common noise directories."""
    pattern_parts = set(pattern.replace("\\", "/").split("/"))
    prune = _GLOB_PRUNE_DIRS - pattern_parts
    results: List[str] = []
    root_str = str(root)
    for dirpath, dirnames, filenames in os.walk(root_str):
        dirnames[:] = [d for d in dirnames if d not in prune]
        rel_dir = os.path.relpath(dirpath, root_str)
        prefix = "" if rel_dir == "." else rel_dir.replace("\\", "/") + "/"
        for name in filenames:
            results.append(prefix + name)
    return results


@register_tool(
    name="glob",
    description="Find files by glob pattern (e.g. '**/*.py'), newest first.",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Glob pattern to match (e.g., '**/*.py')",
            },
            "path": {
                "type": "string",
                "description": "Directory to search in (default: workspace root)",
            },
            "case_sensitive": {
                "type": "boolean",
                "description": "Whether to use case-sensitive matching (default: true)",
            },
            "respect_gitignore": {
                "type": "boolean",
                "description": "Whether to respect .gitignore rules (default: true)",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of results to return (default: 100)",
            },
        },
        "required": ["pattern"],
    },
    enabled=True,
    requires_approval=False,
)
def glob_tool(
    pattern: str,
    path: str = ".",
    case_sensitive: bool = True,
    respect_gitignore: bool = True,
    max_results: int = 100,
) -> Dict[str, Any]:
    """
    Find files matching a glob pattern.

    Args:
        pattern: Glob pattern to match
        path: Directory to search in
        case_sensitive: Case sensitivity
        respect_gitignore: Whether to respect .gitignore
        max_results: Maximum results to return

    Returns:
        Dictionary with matching files
    """
    try:
        resolved = _workspace.resolve_path(path)

        if not resolved.exists():
            return {"success": False, "error": f"Directory not found: {path}"}

        matcher = _compile_glob(pattern, case_sensitive=case_sensitive)
        candidates = _git_ls_files(resolved) if respect_gitignore else None
        if candidates is None:
            candidates = _walk_files(resolved, pattern)

        display_root = _workspace.matching_root(resolved)
        scored: List[tuple[float, int, str]] = []
        for rel in candidates:
            if not matcher.match(rel):
                continue
            match = resolved / rel
            try:
                st = match.stat()
            except OSError:
                continue
            if not stat_module.S_ISREG(st.st_mode):
                continue
            scored.append(
                (st.st_mtime, st.st_size, _workspace.relative_to_root(match, display_root))
            )

        # Sort by modification time (newest first)
        scored.sort(key=lambda item: item[0], reverse=True)

        # Limit results
        truncated = len(scored) > max_results
        matches = [
            {
                "path": rel_path,
                "size": size,
                "modified_at": datetime.fromtimestamp(mtime).isoformat(),
            }
            for mtime, size, rel_path in scored[:max_results]
        ]

        return {
            "success": True,
            "pattern": pattern,
            "path": path,
            "matches": matches,
            "total_matches": len(matches),
            "truncated": truncated,
        }

    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error globbing files: {e}")
        return {"success": False, "error": f"Failed to find files: {str(e)}"}


# =============================================================================
# SEARCH FILE CONTENT TOOL
# =============================================================================


@register_tool(
    name="search_file_content",
    description="Search file contents with a regex (ripgrep when installed). output_mode: "
    "content (matching lines, the default), files (paths with a match) or count (matching "
    "lines per file). context: lines shown around each match. multiline: the pattern can "
    "span lines (. matches newlines).",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "Regex pattern to search for",
            },
            "path": {
                "type": "string",
                "description": "Directory or file to search in (default: workspace root)",
            },
            "file_pattern": {
                "type": "string",
                "description": "Glob pattern to filter files (e.g., '*.py')",
            },
            "case_sensitive": {
                "type": "boolean",
                "description": "Whether to use case-sensitive search (default: true)",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum matches, or files in files/count mode (default: 50)",
            },
            "output_mode": {"type": "string", "enum": ["content", "files", "count"]},
            "context": {
                "type": "integer",
                "description": "Lines before and after each match (content mode, max 10)",
            },
            "multiline": {"type": "boolean", "description": "Let the pattern span lines"},
        },
        "required": ["pattern"],
    },
    enabled=True,
    requires_approval=False,
)
def search_file_content_tool(
    pattern: str,
    path: str = ".",
    file_pattern: Optional[str] = None,
    case_sensitive: bool = True,
    max_results: int = 50,
    output_mode: str = "content",
    context: int = 0,
    multiline: bool = False,
) -> Dict[str, Any]:
    """Search file contents: ripgrep, else git grep, else Python (see grep_engine)."""
    from joshu.tools.grep_engine import (
        Search,
        SearchError,
        git_grep,
        normalize,
        python_search,
        ripgrep,
    )

    error, context = normalize(output_mode, context)
    if error:
        return {"success": False, "error": error}
    try:
        resolved = _workspace.resolve_path(path)

        if not resolved.exists():
            return {"success": False, "error": f"Path not found: {path}"}

        # The workspace or the added directory the path is in; results are
        # relative to it.
        root = max(
            (r for r in _workspace.workspace_dirs() if resolved == r or r in resolved.parents),
            key=lambda r: len(r.parts),
        )
        scope = resolved.relative_to(root).as_posix()

        def fresh() -> Search:
            return Search(
                pattern,
                case_sensitive=case_sensitive,
                max_results=max(1, int(max_results or 50)),
                output_mode=output_mode,
                context=context,
                multiline=bool(multiline),
            )

        # The pattern goes after -e and the paths after --, so neither can be
        # read as an option
        for engine in (ripgrep, git_grep):
            found = engine(fresh(), scope, root, file_pattern, resolved.is_dir())
            if found is not None:
                return found

        if resolved.is_file():
            files_to_search = [resolved]
        else:
            if (
                file_pattern
                and "/" not in file_pattern
                and "\\" not in file_pattern
                and "**" not in file_pattern
            ):
                glob_pattern = f"**/{file_pattern}"
            else:
                glob_pattern = file_pattern or "**/*"
            matcher = _compile_glob(glob_pattern, case_sensitive=True)
            files_to_search = [
                resolved / rel for rel in _walk_files(resolved, glob_pattern) if matcher.match(rel)
            ]
        return python_search(fresh(), files_to_search, lambda f: f.relative_to(root).as_posix())

    except SearchError as e:
        return {"success": False, "error": str(e)}
    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error searching files: {e}")
        return {"success": False, "error": f"Failed to search files: {str(e)}"}


# =============================================================================
# REPLACE (EDIT) TOOL
# =============================================================================


@register_tool(
    name="replace",
    description="Replace exact text in a file. old_string must match the file exactly, including indentation; include enough context to be unique (or set all_occurrences). The user may be asked to approve.",
    parameters={
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "File path (relative to workspace root)",
            },
            "old_string": {
                "type": "string",
                "description": "Exact text to replace (include context for uniqueness)",
            },
            "new_string": {
                "type": "string",
                "description": "Replacement text",
            },
            "all_occurrences": {
                "type": "boolean",
                "description": "Replace all occurrences (default: false, replace first only)",
            },
        },
        "required": ["path", "old_string", "new_string"],
    },
    enabled=True,
    requires_approval=True,  # Requires user confirmation
)
def replace_tool(
    path: str,
    old_string: str,
    new_string: str,
    all_occurrences: bool = False,
) -> Dict[str, Any]:
    """
    Replace text within a file.

    Args:
        path: File path relative to workspace
        old_string: Text to replace
        new_string: Replacement text
        all_occurrences: Whether to replace all occurrences

    Returns:
        Dictionary with replacement status and diff
    """
    try:
        resolved = _workspace.resolve_path(path)

        if not resolved.exists():
            return {"success": False, "error": f"File not found: {path}"}

        if not resolved.is_file():
            return {"success": False, "error": f"Not a file: {path}"}

        if adds_redaction_marker(old_string, new_string):
            return {"success": False, "error": REDACTION_ERROR}

        # Read as-is: keep the file's line endings (CRLF or LF) unchanged
        content = resolved.read_bytes().decode("utf-8")
        if "\r\n" in content:
            old_string = _text_edit.with_line_endings(old_string, "\r\n")
            new_string = _text_edit.with_line_endings(new_string, "\r\n")

        # Check if old_string exists
        if old_string not in content:
            tolerant = (
                None
                if all_occurrences
                else _text_edit.tolerant_replace(content, old_string, new_string)
            )
            if tolerant is not None:
                new_content, first, last = tolerant
                resolved.write_bytes(new_content.encode("utf-8"))
                logger.info(f"Replaced lines {first}-{last} in {resolved} (whitespace-tolerant)")
                return {
                    "success": True,
                    "path": path,
                    "replacements": 1,
                    "diff": _text_edit.generate_diff(
                        content.replace("\r\n", "\n"),
                        new_content.replace("\r\n", "\n"),
                        resolved.name,
                    ),
                    "message": f"Replaced lines {first}-{last}",
                    "note": "old_string matched these lines except for indentation or trailing "
                    "spaces; new_string was indented to match.",
                }
            return {
                "success": False,
                "error": "old_string not found in file. It must match the file exactly, "
                "including indentation and whitespace. Read the file again and copy the "
                "text from it.",
                **_text_edit.closest_match(content, old_string),
            }

        # Count occurrences
        occurrences = content.count(old_string)

        if occurrences > 1 and not all_occurrences:
            return {
                "success": False,
                "error": f"Multiple occurrences found ({occurrences}). Include more context for unique match or set all_occurrences=true.",
                "occurrences": occurrences,
            }

        # Perform replacement
        if all_occurrences:
            new_content = content.replace(old_string, new_string)
        else:
            new_content = content.replace(old_string, new_string, 1)

        # Generate diff
        diff = _text_edit.generate_diff(
            content.replace("\r\n", "\n"), new_content.replace("\r\n", "\n"), resolved.name
        )

        # Write the file (bytes: no newline translation)
        resolved.write_bytes(new_content.encode("utf-8"))

        replaced_count = occurrences if all_occurrences else 1

        logger.info(f"Replaced {replaced_count} occurrence(s) in {resolved}")

        return {
            "success": True,
            "path": path,
            "replacements": replaced_count,
            "diff": diff,
            "message": f"Replaced {replaced_count} occurrence(s)",
        }

    except ValueError as e:
        return {"success": False, "error": str(e)}
    except Exception as e:
        logger.error(f"Error replacing in file: {e}")
        return {"success": False, "error": f"Failed to replace in file: {str(e)}"}


# =============================================================================
# BACKWARD-COMPATIBLE RE-EXPORT PROXY
# =============================================================================

_FORWARD: Dict[str, types.ModuleType] = {
    **{name: _workspace for name in _workspace.__all__},
    **{name: _text_edit for name in _text_edit.__all__},
}


class _FilesystemToolsModule(types.ModuleType):
    """Forward workspace and text-edit attribute access/mutations to their canonical modules."""

    def __getattr__(self, name: str) -> Any:
        target = _FORWARD.get(name)
        if target is not None:
            return getattr(target, name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        target = _FORWARD.get(name)
        if target is not None:
            setattr(target, name, value)
            return
        super().__setattr__(name, value)

    def __delattr__(self, name: str) -> None:
        target = _FORWARD.get(name)
        if target is not None:
            delattr(target, name)
            return
        super().__delattr__(name)

    def __dir__(self) -> List[str]:
        return sorted(set(super().__dir__()) | set(_FORWARD))


sys.modules[__name__].__class__ = _FilesystemToolsModule
