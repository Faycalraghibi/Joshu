"""
code_nav: definitions, references, implementations, type definitions, hover,
the symbols of a file or the workspace, and renames, through the language
server for the file's language (see joshu.core.lsp).

A rename doesn't write files: it returns an apply_patch patch, so the change
goes through the usual approval, undo and error checks.
"""

from __future__ import annotations

import difflib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from joshu.core.tool_registry import register_tool
from joshu.tools.filesystem_tools import get_workspace_root, resolve_path

MAX_LOCATIONS = 50
MAX_SYMBOLS = 200
POSITION_ACTIONS = {
    "definition": "textDocument/definition",
    "references": "textDocument/references",
    "implementation": "textDocument/implementation",
    "type_definition": "textDocument/typeDefinition",
}
ACTIONS = [*POSITION_ACTIONS, "hover", "symbols", "workspace_symbols", "rename"]
# Lines that likely define a symbol, for finding it when no line is given
_DEFINITION = (
    r"(?:def|class|function|func|fn|const|let|var|type|interface|struct|enum|trait|impl)\s+"
)


def locate_symbol(text: str, symbol: str, line: Optional[int]) -> Optional[Tuple[int, int]]:
    """(line, column), 1-based, of `symbol` on `line`, or of its likely definition."""
    lines = text.splitlines()
    word = re.compile(rf"(?<![\w$]){re.escape(symbol)}(?![\w$])")
    if line is not None:
        if not 1 <= line <= len(lines):
            return None
        match = word.search(lines[line - 1])
        return (line, match.start() + 1) if match else None
    definition = re.compile(_DEFINITION + re.escape(symbol) + r"(?![\w$])")
    for number, content in enumerate(lines, 1):
        match = definition.search(content)
        if match:
            return number, match.end() - len(symbol) + 1
    for number, content in enumerate(lines, 1):
        match = word.search(content)
        if match:
            return number, match.start() + 1
    return None


def _label(path: Path, root: Optional[Path] = None) -> str:
    try:
        return str(path.relative_to(root or get_workspace_root().resolve()))
    except ValueError:
        return str(path)


def _source_line(
    path: Path, line: int, cache: Optional[Dict[Path, Optional[List[str]]]] = None
) -> str:
    if cache is not None and path in cache:
        lines = cache[path]
    else:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            lines = None
        if cache is not None:
            cache[path] = lines
    if not lines:
        return ""
    return lines[line - 1].strip()[:160] if 0 < line <= len(lines) else ""


def rename_patch(files: Dict[Path, List[Dict[str, Any]]], root: Path) -> Tuple[str, int]:
    """An apply_patch patch for the rename's edits, and the number of changed lines."""
    from joshu.core.lsp import apply_text_edits

    parts = ["*** Begin Patch"]
    changed = 0
    for path in sorted(files):
        try:
            original = path.read_text(encoding="utf-8")
        except OSError as e:
            raise ValueError(f"Cannot read {path}: {e}") from e
        text = original.replace("\r\n", "\n")
        old = text.split("\n")
        new = apply_text_edits(text, files[path]).split("\n")
        if text.endswith("\n"):  # apply_patch matches lines without the final empty one
            old = old[:-1]
            new = new[:-1] if new[-1:] == [""] else new
        groups = list(difflib.SequenceMatcher(None, old, new).get_grouped_opcodes(2))
        if not groups:
            continue
        parts.append(f"*** Update File: {_label(path, root)}")
        for group in groups:
            parts.append("@@")
            for tag, i1, i2, j1, j2 in group:
                if tag == "equal":
                    parts.extend(" " + line for line in old[i1:i2])
                    continue
                parts.extend("-" + line for line in old[i1:i2])
                parts.extend("+" + line for line in new[j1:j2])
                changed += max(i2 - i1, j2 - j1)
    parts.append("*** End Patch")
    return "\n".join(parts), changed


def _symbol_line(symbol: Any, root: Path, with_path: bool) -> str:
    where = f"{_label(symbol.path, root)}:" if with_path else ""
    container = f" (in {symbol.container})" if symbol.container and with_path else ""
    indent = "  " * symbol.depth
    return f"{indent}{where}{symbol.line}:{symbol.column}: {symbol.kind} {symbol.name}{container}"


@register_tool(
    name="code_nav",
    description="Ask the language server. Position actions (give the file and the symbol; "
    "add line, 1-based, to pick an occurrence, or line and column): definition, references, "
    "implementation (of an interface or abstract method), type_definition, hover (type and "
    "docs), rename (new_name; returns a patch to apply with apply_patch, it doesn't edit). "
    "symbols: the outline of the file. workspace_symbols: symbols across the project "
    "matching `symbol` (path picks the language).",
    parameters={
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ACTIONS},
            "path": {"type": "string"},
            "symbol": {"type": "string"},
            "line": {"type": "integer"},
            "column": {"type": "integer"},
            "new_name": {"type": "string"},
        },
        "required": ["action", "path"],
    },
    enabled=True,
    requires_approval=False,
)
def code_nav_tool(
    action: str,
    path: str,
    symbol: str = "",
    line: Optional[int] = None,
    column: Optional[int] = None,
    new_name: str = "",
) -> Dict[str, Any]:
    from joshu.core.lsp import LSPError, get_lsp_manager

    if action not in ACTIONS:
        return {"success": False, "error": f"action must be one of: {', '.join(ACTIONS)}"}
    if action == "rename" and not new_name.strip():
        return {"success": False, "error": "rename needs new_name"}
    if action == "workspace_symbols" and not symbol:
        return {"success": False, "error": "workspace_symbols needs symbol (the name to find)"}
    try:
        resolved = resolve_path(path)
    except ValueError as e:
        return {"success": False, "error": str(e)}
    if not resolved.is_file():
        return {"success": False, "error": f"File not found: {path}"}

    needs_position = action not in ("symbols", "workspace_symbols")
    if needs_position and (line is None or column is None):
        if not symbol:
            return {
                "success": False,
                "error": "Give symbol (and optionally line), or line and column",
            }
        text = resolved.read_text(encoding="utf-8", errors="replace")
        position = locate_symbol(text, symbol, line)
        if position is None:
            where = f" on line {line}" if line else ""
            return {"success": False, "error": f"'{symbol}' not found{where} in {path}"}
        line, column = position

    manager = get_lsp_manager(get_workspace_root())
    found = manager.client_for(resolved)
    if found is None:
        return {
            "success": False,
            "error": f"No language server for {resolved.suffix} files. Install one (e.g. "
            "pip install basedpyright for Python), or use search_file_content.",
        }
    client, language_id = found
    root = get_workspace_root().resolve()
    try:
        if action == "symbols":
            symbols = client.document_symbols(resolved, language_id)
            return _symbols_response(action, symbols, root, with_path=False)
        if action == "workspace_symbols":
            client.sync(resolved, language_id)
            symbols = client.workspace_symbols(symbol)
            return _symbols_response(action, symbols, root, with_path=True)
        assert line is not None and column is not None
        if action == "hover":
            info = client.hover(resolved, language_id, line, column)
            return {"success": True, "hover": info or "(no information)"}
        if action == "rename":
            files = client.rename(resolved, language_id, line, column, new_name.strip())
            return _rename_response(files, root)
        locations = client.locations(POSITION_ACTIONS[action], resolved, language_id, line, column)
    except (LSPError, OSError, ValueError) as e:
        return {"success": False, "error": f"Language server error: {e}"}

    line_cache: Dict[Path, Optional[List[str]]] = {}
    results = [
        f"{_label(loc.path, root)}:{loc.line}:{loc.column}: {_source_line(loc.path, loc.line, line_cache)}"
        for loc in locations[:MAX_LOCATIONS]
    ]
    response: Dict[str, Any] = {"success": True, "action": action, "results": results}
    if len(locations) > MAX_LOCATIONS:
        response["more"] = len(locations) - MAX_LOCATIONS
    if not results:
        response["message"] = "No results"
    return response


def _symbols_response(
    action: str, symbols: List[Any], root: Path, with_path: bool
) -> Dict[str, Any]:
    results = [_symbol_line(s, root, with_path) for s in symbols[:MAX_SYMBOLS]]
    response: Dict[str, Any] = {"success": True, "action": action, "results": results}
    if len(symbols) > MAX_SYMBOLS:
        response["more"] = len(symbols) - MAX_SYMBOLS
    if not results:
        response["message"] = "No symbols"
    return response


def _rename_response(files: Dict[Path, List[Dict[str, Any]]], root: Path) -> Dict[str, Any]:
    outside = [p for p in files if p != root and root not in p.parents]
    if outside:
        return {
            "success": False,
            "error": "The rename would change files outside the project: "
            + ", ".join(str(p) for p in outside[:5]),
        }
    patch, changed = rename_patch(files, root)
    if not changed:
        return {"success": True, "action": "rename", "message": "The server proposed no changes"}
    return {
        "success": True,
        "action": "rename",
        "files": [_label(p, root) for p in sorted(files)],
        "changed_lines": changed,
        "patch": patch,
        "message": "Nothing was written. Review the patch and call apply_patch with it "
        "to make the rename.",
    }
