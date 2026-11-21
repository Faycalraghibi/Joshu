"""
Instruction files the agent follows.

Read into the system prompt, in this order (later ones are more specific):

    ~/.joshu/AGENTS.md              your instructions for every project
    AGENTS.md, JOSHU.md             in each directory from the repository root
                                    down to the working directory; where a
                                    directory has neither, its CLAUDE.md (or
                                    else GEMINI.md) is read instead
    config/JOSHU.md                 at the repository root (older location)

The repository root is the nearest directory above the working directory that
contains `.git`; without one, only the working directory is searched.

A file can import another with `@path` (relative to the file, outside code
blocks and inline code). Imports are added after the file, up to four levels
deep, each file once. They must stay inside the repository (or, for the user
file, inside ~/.joshu), and protected files (.env, keys) are never imported.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import List, Optional, Set, Tuple

from joshu.core.paths import joshu_home

logger = logging.getLogger(__name__)

INSTRUCTION_FILES = ("AGENTS.md", "JOSHU.md")
# Read when a directory has none of INSTRUCTION_FILES: the first one found
FALLBACK_FILES = ("CLAUDE.md", "GEMINI.md")
MAX_IMPORT_DEPTH = 4
# @path not preceded by a word character (so me@example.com is not one)
_IMPORT = re.compile(r"(?<![\w`@])@((?:~/|\.{1,2}/)?[\w.-]+(?:/[\w.-]+)*)")
LEGACY_FILE = Path("config") / "JOSHU.md"
MAX_TOTAL_CHARS = 40_000


def find_repo_root(start: Path) -> Optional[Path]:
    """The nearest directory at or above `start` that contains .git."""
    start = start.resolve()
    for directory in [start, *start.parents]:
        if (directory / ".git").exists():
            return directory
    return None


def instruction_files(cwd: Optional[Path] = None) -> List[Path]:
    """Instruction files that apply in `cwd`, least specific first."""
    cwd = (cwd or Path.cwd()).resolve()
    files: List[Path] = []

    user_file = joshu_home() / "AGENTS.md"
    if user_file.is_file():
        files.append(user_file)

    root = find_repo_root(cwd) or cwd
    try:
        relative = cwd.relative_to(root)
    except ValueError:
        relative = Path()
    directories = [root]
    for part in relative.parts:
        directories.append(directories[-1] / part)

    legacy = root / LEGACY_FILE
    if legacy.is_file():
        files.append(legacy)

    for directory in directories:
        found = [directory / n for n in INSTRUCTION_FILES if (directory / n).is_file()]
        if not found:
            fallback = next(
                (directory / n for n in FALLBACK_FILES if (directory / n).is_file()), None
            )
            found = [fallback] if fallback is not None else []
        files.extend(f for f in found if f not in files)
    return files


def load_instructions(cwd: Optional[Path] = None) -> str:
    """The text of all applicable instruction files, each under its path."""
    cwd = (cwd or Path.cwd()).resolve()
    root = find_repo_root(cwd) or cwd
    sections: List[str] = []
    total = 0
    seen: Set[Path] = set()
    for path, text in _with_imports(instruction_files(cwd), root, seen):
        if total + len(text) > MAX_TOTAL_CHARS:
            text = text[: max(0, MAX_TOTAL_CHARS - total)] + "\n... (truncated)"
        sections.append(f"From {_display(path, cwd)}:\n{text}")
        total += len(text)
        if total >= MAX_TOTAL_CHARS:
            break
    return "\n\n".join(sections)


def _with_imports(files: List[Path], root: Path, seen: Set[Path]) -> List[Tuple[Path, str]]:
    """Each file's text followed by the files it imports (depth first)."""
    home = joshu_home().resolve()
    result: List[Tuple[Path, str]] = []

    def visit(path: Path, base: Path, depth: int) -> None:
        resolved = path.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        try:
            text = resolved.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as e:
            logger.warning(f"Could not read {path}: {e}")
            return
        if text:
            result.append((resolved, text))
        if depth >= MAX_IMPORT_DEPTH:
            return
        for name in _imports(text):
            target = _import_target(resolved.parent, name, base)
            if target is not None:
                visit(target, base, depth + 1)

    for path in files:
        resolved = path.resolve()
        base = home if resolved == home / "AGENTS.md" or home in resolved.parents else root
        visit(path, base.resolve(), 0)
    return result


def _imports(text: str) -> List[str]:
    """@paths in `text`, outside fenced code blocks and inline code."""
    names: List[str] = []
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:
            continue
        line = re.sub(r"`[^`]*`", "", line)
        names.extend(m.group(1).rstrip(".") for m in _IMPORT.finditer(line))
    return names


def _import_target(directory: Path, name: str, base: Path) -> Optional[Path]:
    """The imported file, or None when it doesn't exist, is outside `base` or is protected."""
    from joshu.core.secrets import is_protected

    target = (Path(name).expanduser() if name.startswith("~/") else directory / name).resolve()
    if not target.is_file() or (target != base and base not in target.parents):
        return None
    if is_protected(str(target)):
        logger.info(f"Not importing protected file {target}")
        return None
    return target


def _display(path: Path, cwd: Path) -> str:
    try:
        return str(path.relative_to(cwd))
    except ValueError:
        home = joshu_home()
        try:
            return f"~/.joshu/{path.relative_to(home)}"
        except ValueError:
            return str(path)
