"""code_nav: implementations, type definitions, symbols, workspace symbols, rename."""

import sys
import textwrap
from pathlib import Path

import pytest

import joshu.core.lsp as lsp
from joshu.core.lsp import (
    LANGUAGES,
    LSPError,
    LSPManager,
    apply_text_edits,
    workspace_edit_files,
)
from joshu.tools import filesystem_tools
from joshu.tools.apply_patch import apply_patch_tool
from joshu.tools.code_nav import code_nav_tool

FAKE_SERVER = textwrap.dedent(
    r"""
    import json, sys

    def read():
        length = None
        while True:
            line = sys.stdin.buffer.readline()
            if not line:
                sys.exit(0)
            line = line.strip()
            if not line:
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        return json.loads(sys.stdin.buffer.read(length))

    def send(message):
        body = json.dumps(message).encode()
        sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        sys.stdout.buffer.flush()

    def rng(line, start, end):
        return {"start": {"line": line, "character": start}, "end": {"line": line, "character": end}}

    texts = {}
    while True:
        message = read()
        method = message.get("method")
        params = message.get("params") or {}
        reply = None
        if method == "initialize":
            reply = {"capabilities": {}}
        elif method == "textDocument/didOpen":
            texts[params["textDocument"]["uri"]] = params["textDocument"]["text"]
            continue
        elif method in ("textDocument/implementation", "textDocument/typeDefinition"):
            uri = params["textDocument"]["uri"]
            line = 4 if method.endswith("implementation") else 0
            reply = [{"targetUri": uri, "targetRange": rng(line, 0, 9),
                      "targetSelectionRange": rng(line, 6, 10)}]
        elif method == "textDocument/documentSymbol":
            reply = [{"name": "Shape", "kind": 5, "range": rng(0, 0, 30), "selectionRange": rng(0, 6, 11),
                      "children": [{"name": "area", "kind": 6, "range": rng(1, 4, 20),
                                    "selectionRange": rng(1, 8, 12)}]},
                     {"name": "total", "kind": 12, "range": rng(6, 0, 10), "selectionRange": rng(6, 4, 9)}]
        elif method == "workspace/symbol":
            uri = next(iter(texts))
            reply = [{"name": "Shape", "kind": 5, "containerName": "shapes",
                      "location": {"uri": uri, "range": rng(0, 6, 11)}},
                     "junk"]
        elif method == "textDocument/rename":
            uri = params["textDocument"]["uri"]
            other = uri.replace("shapes.py", "use.py")
            new = params["newName"]
            reply = {"documentChanges": [
                {"textDocument": {"uri": uri, "version": 1},
                 "edits": [{"range": rng(6, 4, 9), "newText": new},
                           {"range": rng(8, 6, 11), "newText": new}]},
                {"textDocument": {"uri": other, "version": None},
                 "edits": [{"range": rng(0, 19, 24), "newText": new},
                           {"range": rng(1, 0, 5), "newText": new}]}]}
        elif method == "shutdown":
            reply = None
        elif method == "exit":
            sys.exit(0)
        if "id" in message:
            send({"jsonrpc": "2.0", "id": message["id"], "result": reply})
    """
)

SHAPES = (
    "class Shape:\n"
    "    def area(self):\n"
    "        raise NotImplementedError\n"
    "\n"
    "class Square(Shape):\n"
    "    pass\n"
    "def total(shapes):\n"
    "    return 0\n"
    "print(total([]))\n"
)


@pytest.fixture
def workspace(tmp_path):
    server = tmp_path / "fake_server.py"
    server.write_text(FAKE_SERVER, encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "shapes.py").write_text(SHAPES, encoding="utf-8")
    (project / "use.py").write_text("from shapes import total\ntotal([])\n", encoding="utf-8")
    filesystem_tools.set_workspace_root(project)
    lsp.reset_lsp_manager()
    lsp._manager = LSPManager(root=project, settings={"python": [sys.executable, str(server)]})
    yield project
    lsp.reset_lsp_manager()
    filesystem_tools._workspace_root = None


def test_implementation_and_type_definition(workspace):
    found = code_nav_tool("implementation", "shapes.py", symbol="area", line=2)
    assert found["results"] == ["shapes.py:5:7: class Square(Shape):"]
    typed = code_nav_tool("type_definition", "shapes.py", symbol="total", line=9)
    assert typed["results"] == ["shapes.py:1:7: class Shape:"]


def test_file_symbols_are_an_outline(workspace):
    result = code_nav_tool("symbols", "shapes.py")

    assert result["results"] == ["1:7: class Shape", "  2:9: method area", "7:5: function total"]


def test_workspace_symbols_need_a_name_and_skip_junk(workspace):
    assert not code_nav_tool("workspace_symbols", "shapes.py")["success"]

    result = code_nav_tool("workspace_symbols", "shapes.py", symbol="Sha")

    assert result["results"] == ["shapes.py:1:7: class Shape (in shapes)"]


def test_rename_returns_a_patch_that_applies(workspace):
    result = code_nav_tool("rename", "shapes.py", symbol="total", new_name="sum_all")

    assert result["success"] and result["files"] == ["shapes.py", "use.py"]
    assert result["changed_lines"] == 4
    assert "apply_patch" in result["message"]
    assert (workspace / "shapes.py").read_text(encoding="utf-8") == SHAPES  # nothing written

    applied = apply_patch_tool(result["patch"])

    assert applied["success"], applied
    assert "def sum_all(shapes):" in (workspace / "shapes.py").read_text(encoding="utf-8")
    assert "print(sum_all([]))" in (workspace / "shapes.py").read_text(encoding="utf-8")
    assert (workspace / "use.py").read_text(encoding="utf-8") == (
        "from shapes import sum_all\nsum_all([])\n"
    )


def test_rename_needs_a_new_name(workspace):
    result = code_nav_tool("rename", "shapes.py", symbol="total")

    assert not result["success"] and "new_name" in result["error"]


def test_unknown_action(workspace):
    assert "action must be one of" in code_nav_tool("explode", "shapes.py")["error"]


# ----------------------------------------------------------------- helpers


def test_apply_text_edits_from_the_end():
    edits = [
        {
            "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}},
            "newText": "abc",
        },
        {
            "range": {"start": {"line": 1, "character": 2}, "end": {"line": 1, "character": 3}},
            "newText": "Z",
        },
    ]

    assert apply_text_edits("x = 1\nyyy\n", edits) == "abc = 1\nyyZ\n"


def test_workspace_edit_with_file_operations_is_refused(tmp_path):
    uri = (tmp_path / "a.py").as_uri()
    assert workspace_edit_files({"changes": {uri: [{"newText": "x"}]}}) == {
        (tmp_path / "a.py").resolve(): [{"newText": "x"}]
    }
    with pytest.raises(LSPError, match="rename a file"):
        workspace_edit_files(
            {"documentChanges": [{"kind": "rename", "oldUri": uri, "newUri": uri}]}
        )


@pytest.mark.parametrize(
    "name, language",
    [
        ("a.cpp", "cpp"),
        ("a.h", "cpp"),
        ("A.java", "java"),
        ("a.cs", "csharp"),
        ("a.rb", "ruby"),
        ("a.php", "php"),
    ],
)
def test_more_languages(name, language):
    assert lsp.language_for(Path(name)) == language
    assert LANGUAGES[language][1]  # has candidate servers
