"""search_file_content: arguments reach git grep as data, results stay in scope."""

import subprocess

import pytest

from joshu.tools import filesystem_tools
from joshu.tools.filesystem_tools import search_file_content_tool


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def files(result):
    return sorted(m["file"] for m in result["matches"])


def test_pattern_starting_with_dashes_is_searched_as_text(repo):
    (repo / "cli.py").write_text('parser.add_argument("--count")\n', encoding="utf-8")
    (repo / "other.py").write_text("nothing here\n", encoding="utf-8")

    result = search_file_content_tool("--count")

    assert result["success"]
    assert files(result) == ["cli.py"]


def test_file_pattern_filters_files(repo):
    (repo / "a.py").write_text("NEEDLE\n", encoding="utf-8")
    (repo / "b.txt").write_text("NEEDLE\n", encoding="utf-8")

    result = search_file_content_tool("NEEDLE", file_pattern="*.py")

    assert files(result) == ["a.py"]


def test_path_to_a_file_searches_only_that_file(repo):
    (repo / "sub").mkdir()
    (repo / "sub" / "a.py").write_text("NEEDLE\n", encoding="utf-8")
    (repo / "sub" / "b.py").write_text("NEEDLE\n", encoding="utf-8")

    result = search_file_content_tool("NEEDLE", path="sub/a.py")

    assert files(result) == ["sub/a.py"]


def test_paths_are_relative_to_the_workspace(repo):
    (repo / "sub").mkdir()
    (repo / "sub" / "a.py").write_text("NEEDLE\n", encoding="utf-8")
    (repo / "top.py").write_text("NEEDLE\n", encoding="utf-8")

    result = search_file_content_tool("NEEDLE", path="sub")

    assert files(result) == ["sub/a.py"]


def test_no_match_does_not_scan_ignored_files(repo):
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    (repo / "debug.log").write_text("NEEDLE\n", encoding="utf-8")
    (repo / "app.py").write_text("nothing\n", encoding="utf-8")

    result = search_file_content_tool("NEEDLE")

    assert result["success"]
    assert files(result) == []


def test_python_regex_syntax_works(repo):
    (repo / "a.py").write_text("value = 42\n", encoding="utf-8")

    result = search_file_content_tool(r"value = \d+")

    assert files(result) == ["a.py"]


@pytest.fixture
def extra_dir(tmp_path_factory):
    extra = tmp_path_factory.mktemp("extra")
    yield extra
    filesystem_tools._extra_dirs.clear()


@pytest.mark.parametrize("is_git", [True, False])
def test_added_directory_is_searched(repo, extra_dir, is_git):
    if is_git:
        subprocess.run(["git", "init", "-q"], cwd=extra_dir, check=True)
    (extra_dir / "lib.py").write_text("NEEDLE\n", encoding="utf-8")
    filesystem_tools.add_workspace_dir(extra_dir)

    result = search_file_content_tool("NEEDLE", path=str(extra_dir))

    assert result["success"]
    assert files(result) == ["lib.py"]


def test_python_fallback_prunes_noise_dirs_and_skips_binaries(tmp_path, monkeypatch):
    filesystem_tools.set_workspace_root(tmp_path)
    try:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("NEEDLE = 1\n", encoding="utf-8")
        (tmp_path / "src" / "blob.bin").write_bytes(b"\x00\x01NEEDLE\x02\x00")
        for noise in (".venv", ".joshuvenv", "node_modules", "__pycache__"):
            d = tmp_path / noise
            d.mkdir()
            (d / "noise.py").write_text("NEEDLE = 0\n", encoding="utf-8")

        # Outside a repository ripgrep, when installed, skips the same folders
        assert files(search_file_content_tool("NEEDLE")) == ["src/app.py"]

        from joshu.tools import grep_engine

        monkeypatch.setattr(grep_engine.shutil, "which", lambda name: None)  # no ripgrep
        result = search_file_content_tool("NEEDLE")
        assert result["success"]
        assert result["method"] == "regex"
        assert files(result) == ["src/app.py"]
    finally:
        filesystem_tools._workspace_root = None
