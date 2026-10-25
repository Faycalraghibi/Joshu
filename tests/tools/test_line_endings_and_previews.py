"""write_file keeps a file's line endings; the approval preview shows what replace will do."""

import json

import pytest

from joshu.core.permissions import build_preview
from joshu.tools import filesystem_tools
from joshu.tools.edit_tools import notebook_edit_tool
from joshu.tools.filesystem_tools import write_file_tool


@pytest.fixture
def workspace(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def test_new_file_is_written_as_given(workspace):
    write_file_tool("a.py", "x = 1\ny = 2\n")
    assert (workspace / "a.py").read_bytes() == b"x = 1\ny = 2\n"


def test_crlf_content_is_not_doubled(workspace):
    write_file_tool("a.txt", "one\r\ntwo\r\n")
    assert (workspace / "a.txt").read_bytes() == b"one\r\ntwo\r\n"


def test_crlf_file_stays_crlf(workspace):
    (workspace / "a.bat").write_bytes(b"@echo off\r\necho hi\r\n")
    write_file_tool("a.bat", "@echo off\necho bye\n")
    assert (workspace / "a.bat").read_bytes() == b"@echo off\r\necho bye\r\n"


def test_lf_file_stays_lf(workspace):
    (workspace / "a.sh").write_bytes(b"echo hi\n")
    write_file_tool("a.sh", "echo bye\r\n")
    assert (workspace / "a.sh").read_bytes() == b"echo bye\n"


def test_notebook_keeps_lf(workspace):
    notebook = {
        "cells": [{"cell_type": "code", "id": "c1", "source": ["x = 1"], "metadata": {}}],
        "metadata": {},
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    (workspace / "n.ipynb").write_bytes(json.dumps(notebook).encode() + b"\n")
    notebook_edit_tool("n.ipynb", "x = 2", cell_id="c1")
    assert b"\r\n" not in (workspace / "n.ipynb").read_bytes()


def test_replace_preview_shows_a_whitespace_tolerant_edit(workspace):
    (workspace / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")

    preview = build_preview(
        "replace",
        {
            "path": "app.py",
            "old_string": "def f():  \n    return 1",
            "new_string": "def f():\n    return 2",
        },
    )

    assert "will fail" not in preview
    assert "+    return 2" in preview


def test_replace_preview_says_when_nothing_matches(workspace):
    (workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
    preview = build_preview("replace", {"path": "app.py", "old_string": "y = 2", "new_string": "z"})
    assert "not found" in preview
