"""search_file_content: output modes, context lines, multiline, on every engine."""

import shutil
import subprocess

import pytest

from joshu.tools import filesystem_tools, grep_engine
from joshu.tools.filesystem_tools import search_file_content_tool

APP = "import os\n\ndef run():\n    value = compute()\n    return value\n\n\ndef compute():\n    return 1\n"
UTIL = "def compute_twice():\n    return compute() + compute()\n"

ENGINES = ["ripgrep", "git grep", "regex"]


@pytest.fixture(params=ENGINES)
def engine(request, tmp_path, monkeypatch):
    if request.param == "ripgrep" and shutil.which("rg") is None:
        pytest.skip("ripgrep not installed")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "app.py").write_text(APP, encoding="utf-8")
    (tmp_path / "util.py").write_text(UTIL, encoding="utf-8")
    (tmp_path / "notes.md").write_text("compute things\n", encoding="utf-8")
    filesystem_tools.set_workspace_root(tmp_path)
    if request.param != "ripgrep":
        monkeypatch.setattr(grep_engine.shutil, "which", lambda name: None)
    if request.param == "regex":
        monkeypatch.setattr(grep_engine, "git_grep", lambda *args: None)
        monkeypatch.setattr(filesystem_tools, "_git_ls_files", lambda root: None, raising=False)
    yield request.param
    filesystem_tools._workspace_root = None


def test_content_is_the_default(engine):
    result = search_file_content_tool(r"compute\(\)", file_pattern="*.py")

    assert result["method"] == engine
    assert sorted((m["file"], m["line_number"]) for m in result["matches"]) == [
        ("app.py", 4),
        ("app.py", 8),
        ("util.py", 2),
    ]


def test_files_mode(engine):
    result = search_file_content_tool("compute", output_mode="files")

    assert sorted(result["files"]) == ["app.py", "notes.md", "util.py"]
    assert result["total_files"] == 3


def test_count_mode_counts_matching_lines(engine):
    result = search_file_content_tool("compute", output_mode="count", file_pattern="*.py")

    assert sorted((c["file"], c["count"]) for c in result["counts"]) == [
        ("app.py", 2),
        ("util.py", 2),
    ]
    assert result["total_matches"] == 4


def test_max_results_limits_files_in_files_mode(engine):
    result = search_file_content_tool("compute", output_mode="files", max_results=1)

    assert len(result["files"]) == 1 and "truncated" in result


def test_context_lines(engine):
    result = search_file_content_tool("value = compute", context=1)

    (match,) = result["matches"]
    assert match["line_number"] == 4
    assert match["before"] == ["3: def run():"]
    assert match["after"] == ["5:     return value"]


def test_multiline(engine):
    result = search_file_content_tool(r"def run\(\):.*?return value", multiline=True)

    assert [(m["file"], m["line_number"]) for m in result["matches"]] == [("app.py", 3)]


def test_bad_arguments():
    assert "output_mode must be" in search_file_content_tool("x", output_mode="lines")["error"]


def test_invalid_regex_is_reported(engine):
    result = search_file_content_tool("(unclosed", multiline=True)

    assert not result["success"] and "regex" in result["error"].lower()
