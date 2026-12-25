"""
Text editing helpers for file tools.

Provides line-ending normalization/detection, unified diff generation,
whitespace-tolerant replacement, and fuzzy closest-match diagnostics.
"""

from __future__ import annotations

from difflib import SequenceMatcher, unified_diff
from typing import Any, Dict, Optional, Tuple, Union


def detect_line_ending(text: Union[str, bytes]) -> str:
    """Return '\\r\\n' if CRLF appears in `text`, otherwise '\\n'."""
    if isinstance(text, bytes):
        return "\r\n" if b"\r\n" in text else "\n"
    return "\r\n" if "\r\n" in text else "\n"


def with_line_endings(text: str, eol: str) -> str:
    """Normalize line endings in `text` to `eol`."""
    return text.replace("\r\n", "\n").replace("\n", eol)


def generate_diff(original: str, modified: str, filename: str) -> str:
    """
    Generate a unified diff between original and modified content.

    Args:
        original: Original file content
        modified: Modified file content
        filename: Name of the file for diff header

    Returns:
        Unified diff string
    """
    original_lines = original.splitlines(keepends=True)
    modified_lines = modified.splitlines(keepends=True)

    diff = unified_diff(
        original_lines,
        modified_lines,
        fromfile=f"a/{filename}",
        tofile=f"b/{filename}",
    )

    return "".join(diff)


def _leading(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def tolerant_replace(
    content: str, old_string: str, new_string: str
) -> Optional[Tuple[str, int, int]]:
    """
    Replace `old_string` where it matches only up to whitespace: trailing
    spaces, and indentation off by the same amount on every line (the usual
    reasons a model's old_string misses). Applies only when exactly one block
    of whole lines matches; `new_string` is re-indented by the same amount.

    Returns (new content, first line, last line), or None.
    """
    eol = detect_line_ending(content)
    lines = content.replace("\r\n", "\n").split("\n")
    wanted = old_string.replace("\r\n", "\n").strip("\n").split("\n")
    if not any(line.strip() for line in wanted) or len(wanted) > len(lines):
        return None
    key = [line.strip() for line in wanted]
    anchor = next(i for i, line in enumerate(wanted) if line.strip())

    found = []
    for start in range(len(lines) - len(wanted) + 1):
        window = lines[start : start + len(wanted)]
        if [line.strip() for line in window] != key:
            continue
        # The same indentation change on every non-blank line
        shift = len(_leading(window[anchor])) - len(_leading(wanted[anchor]))
        if all(
            len(_leading(f)) - len(_leading(w)) == shift
            for f, w in zip(window, wanted)
            if w.strip()
        ):
            found.append((start, shift, _leading(window[anchor])))
        if len(found) > 1:
            return None
    if len(found) != 1:
        return None

    start, shift, file_indent = found[0]
    unit = "\t" if file_indent.startswith("\t") else " "
    replacement = []
    for line in new_string.replace("\r\n", "\n").strip("\n").split("\n") if new_string else []:
        if not line.strip():
            replacement.append("")
        elif shift > 0:
            replacement.append(unit * shift + line)
        else:
            cut = min(-shift, len(_leading(line)))
            replacement.append(line[cut:])
    new_lines = lines[:start] + replacement + lines[start + len(wanted) :]
    return eol.join(new_lines), start + 1, start + len(wanted)


def closest_match(content: str, old_string: str, max_lines: int = 20000) -> Dict[str, Any]:
    """
    Where the file has text most like `old_string`, so the model can copy the
    real text instead of guessing again.
    """
    lines = content.replace("\r\n", "\n").split("\n")
    wanted = old_string.replace("\r\n", "\n").strip("\n").split("\n")
    if not any(line.strip() for line in wanted) or len(lines) > max_lines:
        return {}

    size = len(wanted)
    wanted_stripped = [line.strip() for line in wanted]
    first = wanted_stripped[0]
    best_ratio, best_start = 0.0, -1
    for start in range(0, max(1, len(lines) - size + 1)):
        window = lines[start : start + size]
        stripped = [line.strip() for line in window]
        if stripped == wanted_stripped:
            snippet = "\n".join(window)
            return {
                "hint": f"Lines {start + 1}-{start + size} match except for indentation or "
                "whitespace. Use the exact text below as old_string.",
                "closest_match": snippet,
            }
        # Cheap filter before the expensive comparison
        if first and size > 1 and SequenceMatcher(None, first, stripped[0]).quick_ratio() < 0.5:
            continue
        ratio = SequenceMatcher(None, "\n".join(wanted_stripped), "\n".join(stripped)).ratio()
        if ratio > best_ratio:
            best_ratio, best_start = ratio, start

    if best_start < 0 or best_ratio < 0.6:
        return {}
    snippet = "\n".join(lines[best_start : best_start + size])
    return {
        "hint": f"The most similar text is at lines {best_start + 1}-{best_start + size} "
        f"({best_ratio:.0%} similar). If that is what you meant, use it as old_string.",
        "closest_match": snippet,
    }


# Backward-compatible private aliases
_with_line_endings = with_line_endings
_closest_match = closest_match

__all__ = [
    "_closest_match",
    "_leading",
    "_with_line_endings",
    "closest_match",
    "detect_line_ending",
    "generate_diff",
    "tolerant_replace",
    "with_line_endings",
]
