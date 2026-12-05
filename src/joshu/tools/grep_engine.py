"""
The engines behind search_file_content: ripgrep when installed, else git grep,
else a Python search. All three give the same result shapes:

    content  matches: [{file, line_number, content, before?, after?}]
    files    files: [path, ...]
    count    counts: [{file, count}]   (matching lines per file)

Context lines (`context`) and patterns spanning lines (`multiline`) use
ripgrep, or the Python search without it (git grep can't tell context lines
from matches in a machine-readable way, and doesn't search across lines).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

from joshu.core.secrets import is_protected

OUTPUT_MODES = ("content", "files", "count")
# Folders never searched (the same as the glob tool's walk)
PRUNE_DIRS = frozenset({".git", ".venv", ".joshuvenv", "node_modules", "__pycache__"})
MAX_CONTEXT = 10
LINE_CHARS = 200


class SearchError(ValueError):
    """The pattern is invalid (reported to the model, no fallback)."""


@dataclass
class Search:
    pattern: str
    case_sensitive: bool = True
    max_results: int = 50
    output_mode: str = "content"
    context: int = 0
    multiline: bool = False
    matches: List[Dict[str, Any]] = field(default_factory=list)
    counts: Dict[str, int] = field(default_factory=dict)
    truncated: bool = False

    def full(self) -> bool:
        size = len(self.matches) if self.output_mode == "content" else len(self.counts)
        return size >= self.max_results

    def add_match(self, file: str, line: int, text: str, before: List[str]) -> bool:
        """Record a match; False once max_results is reached."""
        if is_protected(file):
            return True
        if self.output_mode != "content":
            if file not in self.counts and self.full():
                self.truncated = True
                return False
            self.counts[file] = self.counts.get(file, 0) + 1
            return True
        if self.full():
            self.truncated = True
            return False
        entry: Dict[str, Any] = {
            "file": file,
            "line_number": line,
            "content": text.strip()[:LINE_CHARS],
        }
        if self.context:
            entry["before"] = list(before)
            entry["after"] = []
        self.matches.append(entry)
        return True

    def add_after(self, file: str, line: int, text: str) -> None:
        if not self.context or not self.matches:
            return
        last = self.matches[-1]
        if last["file"] == file and line > last["line_number"]:
            if len(last["after"]) < self.context:
                last["after"].append(_numbered(line, text))

    def result(self, method: str) -> Dict[str, Any]:
        response: Dict[str, Any] = {
            "success": True,
            "pattern": self.pattern,
            "method": method,
        }
        if self.output_mode == "content":
            response["matches"] = self.matches
            response["total_matches"] = len(self.matches)
        elif self.output_mode == "files":
            response["files"] = list(self.counts)
            response["total_files"] = len(self.counts)
        else:
            response["counts"] = [{"file": f, "count": n} for f, n in self.counts.items()]
            response["total_matches"] = sum(self.counts.values())
        if self.truncated:
            response["truncated"] = f"Stopped at max_results={self.max_results}"
        return response


def _numbered(line: int, text: str) -> str:
    return f"{line}: {text.rstrip()[:LINE_CHARS]}"


# ------------------------------------------------------------------ ripgrep


def ripgrep(
    search: Search, scope: str, root: Path, file_pattern: Optional[str], is_dir: bool
) -> Optional[Dict[str, Any]]:
    """Search with rg --json; None when ripgrep isn't installed or fails."""
    rg = shutil.which("rg")
    if rg is None:
        return None
    cmd = [rg, "--json", "--no-config", "--hidden"]
    # Outside a repository there's no .gitignore: skip what the Python walk skips
    for name in sorted(PRUNE_DIRS):
        cmd += ["--glob", f"!{name}"]
    if not search.case_sensitive:
        cmd.append("-i")
    if search.multiline:
        cmd += ["-U", "--multiline-dotall"]
    if search.context and search.output_mode == "content":
        cmd += ["-C", str(search.context)]
    if file_pattern and is_dir:
        cmd += ["--glob", file_pattern]
    cmd += ["-e", search.pattern, "--", scope]
    try:
        process = subprocess.Popen(
            cmd,
            cwd=root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None

    pending: Deque[str] = deque(maxlen=max(1, search.context))
    current = ""
    stopped = False
    assert process.stdout is not None
    for raw in process.stdout:
        try:
            event = json.loads(raw)
        except ValueError:
            continue
        kind = event.get("type")
        data = event.get("data") or {}
        if kind == "begin":
            current = _rg_path(data)
            pending.clear()
            continue
        if kind not in ("match", "context"):
            continue
        line = int(data.get("line_number") or 0)
        text = str((data.get("lines") or {}).get("text", ""))
        if kind == "context":
            search.add_after(current, line, text)
            pending.append(_numbered(line, text))
            continue
        before = [p for p in pending if int(p.split(":", 1)[0]) < line]
        pending.clear()
        if not search.add_match(current, line, text.split("\n")[0], before):
            stopped = True
            break
    if stopped:
        process.kill()
    _, stderr = process.communicate()
    if not stopped and process.returncode not in (0, 1):
        if "regex" in stderr.lower():
            raise SearchError(f"Invalid regex pattern: {stderr.strip()[:500]}")
        return None
    return search.result("ripgrep")


def _rg_path(data: Dict[str, Any]) -> str:
    path = str((data.get("path") or {}).get("text", ""))
    path = path.replace("\\", "/")
    return path[2:] if path.startswith("./") else path


# ----------------------------------------------------------------- git grep


def git_grep(
    search: Search, scope: str, root: Path, file_pattern: Optional[str], is_dir: bool
) -> Optional[Dict[str, Any]]:
    """Search with git grep (no context, not multiline); None when it can't run here."""
    if search.multiline or (search.context and search.output_mode == "content"):
        return None
    if is_dir and file_pattern:
        pathspec = file_pattern if scope == "." else f"{scope}/{file_pattern}"
    else:
        pathspec = scope
    cmd = ["git", "grep", "-n", "--no-color", "--untracked", "-P", "-z"]
    if not search.case_sensitive:
        cmd.append("-i")
    if search.output_mode == "files":
        cmd.append("-l")
    elif search.output_mode == "count":
        cmd.append("-c")
    cmd += ["-e", search.pattern, "--", pathspec]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=root,
        )
    except (subprocess.SubprocessError, FileNotFoundError):
        return None
    # 0: matches, 1: no match. Anything else (not a repository, no PCRE
    # support, a path outside the repository) uses the fallback.
    if result.returncode not in (0, 1):
        return None
    if search.output_mode == "files":
        for name in result.stdout.split("\0"):
            if name and not search.add_match(name, 0, "", []):
                break
    elif search.output_mode == "count":
        for line in result.stdout.splitlines():
            name, _, number = line.partition("\0")
            if not name or is_protected(name):
                continue
            if name not in search.counts and search.full():
                search.truncated = True
                break
            search.counts[name] = int(number or 0)
    else:
        for line in result.stdout.splitlines():
            name, _, rest = line.partition("\0")
            number, _, text = rest.partition("\0")
            if not number.isdigit():
                continue
            if not search.add_match(name, int(number), text, []):
                break
    return search.result("git grep")


# ------------------------------------------------------------------- python


def python_search(
    search: Search, files: List[Path], label: Callable[[Path], str]
) -> Dict[str, Any]:
    """Search the given files with Python's re."""
    flags = 0 if search.case_sensitive else re.IGNORECASE
    if search.multiline:
        flags |= re.DOTALL | re.MULTILINE
    try:
        regex = re.compile(search.pattern, flags)
    except re.error as e:
        raise SearchError(f"Invalid regex pattern: {e}") from e

    for file_path in files:
        if not file_path.is_file() or is_protected(file_path.as_posix()):
            continue
        try:
            with open(file_path, "rb") as handle:
                head = handle.read(8192)
                if b"\x00" in head:
                    continue
                raw = head + handle.read()
        except OSError:
            continue
        content = raw.decode("utf-8", errors="ignore")
        lines = content.splitlines()
        name = label(file_path)
        for number in _matching_lines(regex, content, lines, search.multiline):
            before = [
                _numbered(n, lines[n - 1]) for n in range(max(1, number - search.context), number)
            ]
            if not search.add_match(name, number, lines[number - 1] if lines else "", before):
                return search.result("regex")
            for n in range(number + 1, min(len(lines), number + search.context) + 1):
                search.add_after(name, n, lines[n - 1])
    return search.result("regex")


def _matching_lines(
    regex: "re.Pattern[str]", content: str, lines: List[str], multiline: bool
) -> List[int]:
    """1-based numbers of the lines where matches start, in order."""
    if not multiline:
        return [i for i, line in enumerate(lines, 1) if regex.search(line)]
    found: List[int] = []
    for match in regex.finditer(content):
        number = content.count("\n", 0, match.start()) + 1
        if number <= len(lines):
            found.append(number)
    return found


def normalize(output_mode: str, context: Any) -> Tuple[Optional[str], int]:
    """An error for an unknown mode, and the context clamped to 0..MAX_CONTEXT."""
    error = (
        None
        if output_mode in OUTPUT_MODES
        else (f"output_mode must be one of: {', '.join(OUTPUT_MODES)}")
    )
    try:
        lines = int(context or 0)
    except (TypeError, ValueError):
        lines = 0
    return error, max(0, min(lines, MAX_CONTEXT))
