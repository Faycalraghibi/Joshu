"""
Shared YAML frontmatter parser for Markdown files.

Used by skills, auto-memory notes, custom slash commands, and sub-agent
definitions so delimiter handling, YAML parsing, and line-based fallback stay
consistent across the codebase.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Tuple

_FRONTMATTER_RE = re.compile(
    r"\A---[ \t]*\r?\n(?:(.*?)\r?\n)?---[ \t]*(?:\r?\n|\Z)",
    re.DOTALL,
)


def _parse_simple_lines(block: str) -> Dict[str, Any]:
    """Fallback parser for simple `key: value` lines when YAML parsing fails."""
    fields: Dict[str, Any] = {}
    for line in block.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            fields[key.strip()] = value.split(" #")[0].strip().strip("\"'")
    return fields


def parse_frontmatter(text: str, *, strict: bool = False) -> Tuple[Dict[str, Any], str]:
    """
    Split leading `---`-delimited YAML frontmatter from a Markdown document.

    Args:
        text: Full document text.
        strict: When True, re-raise `yaml.YAMLError` if the frontmatter block is
            not valid YAML or does not parse to a mapping (empty blocks still
            yield `{}`). When False (default), fall back to simple `key: value`
            line parsing on invalid YAML.

    Returns:
        `(metadata, body)` where `metadata` is a string-keyed dict (empty when
        no frontmatter is present) and `body` is the remaining document text.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    block = match.group(1) or ""
    body = text[match.end() :]
    if not block.strip():
        return {}, body

    import yaml

    try:
        data = yaml.safe_load(block)
    except yaml.YAMLError:
        if strict:
            raise
        return _parse_simple_lines(block), body

    if data is None:
        return {}, body
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items()}, body
    if strict:
        raise yaml.YAMLError("Frontmatter must be a YAML mapping")
    return _parse_simple_lines(block), body
