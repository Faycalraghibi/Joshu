"""Listing checks .gitignore once; saving memory keeps what the user wrote; huge pages are refused."""

import subprocess
from unittest.mock import MagicMock, patch

import pytest

from joshu.tools import filesystem_tools
from joshu.tools import memory as memory_module
from joshu.tools.filesystem_tools import glob_tool, list_directory_tool


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / ".gitignore").write_text("*.log\n", encoding="utf-8")
    for i in range(30):
        (tmp_path / f"f{i}.py").write_text("x", encoding="utf-8")
        (tmp_path / f"f{i}.log").write_text("x", encoding="utf-8")
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def count_check_ignore(monkeypatch):
    calls = []
    real = subprocess.run

    def run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "check-ignore" in cmd:
            calls.append(cmd)
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(filesystem_tools.subprocess, "run", run)
    return calls


def test_glob_checks_gitignore_once(repo, monkeypatch):
    calls = count_check_ignore(monkeypatch)

    result = glob_tool("*")

    paths = {m["path"] for m in result["matches"]}
    assert "f3.py" in paths and "f3.log" not in paths
    assert len(calls) <= 1


def test_glob_uses_git_ls_files_and_skips_ignored_dirs(repo, monkeypatch):
    (repo / ".gitignore").write_text("*.log\nvenv_dir/\n", encoding="utf-8")
    ignored_dir = repo / "venv_dir"
    ignored_dir.mkdir()
    (ignored_dir / "lib.py").write_text("x = 1", encoding="utf-8")
    sub = repo / "pkg"
    sub.mkdir()
    (sub / "mod.py").write_text("y = 2", encoding="utf-8")

    check_ignore_calls = count_check_ignore(monkeypatch)
    result = glob_tool("**/*.py")

    assert result["success"] is True
    paths = {m["path"].replace("\\", "/") for m in result["matches"]}
    assert "pkg/mod.py" in paths
    assert "f0.py" in paths
    assert "venv_dir/lib.py" not in paths
    assert len(check_ignore_calls) == 0


def test_glob_outside_git_prunes_noise_dirs(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    try:
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("x = 1", encoding="utf-8")
        for noise in (".venv", ".joshuvenv", "node_modules", "__pycache__"):
            d = tmp_path / noise
            d.mkdir()
            (d / "noise.py").write_text("x = 0", encoding="utf-8")

        result = glob_tool("**/*.py")
        assert result["success"] is True
        paths = {m["path"].replace("\\", "/") for m in result["matches"]}
        assert paths == {"src/app.py"}
    finally:
        filesystem_tools._workspace_root = None


def test_list_directory_checks_gitignore_once(repo, monkeypatch):
    calls = count_check_ignore(monkeypatch)

    result = list_directory_tool(".")

    names = {e["name"] for e in result["entries"]}
    assert "f3.py" in names and "f3.log" not in names
    assert len(calls) == 1


def test_saving_a_memory_keeps_what_the_user_wrote(tmp_path, monkeypatch):
    path = tmp_path / "JOSHU.md"
    monkeypatch.setattr(memory_module, "get_memory_path", lambda: path)
    monkeypatch.setattr(memory_module, "ensure_memory_dir", lambda: None)
    memory_module.save_memory_to_file(["uses pytest"])
    path.write_text(
        path.read_text(encoding="utf-8") + "\n## My notes\n\nDeploy on Fridays only.\n",
        encoding="utf-8",
    )

    memory_module.save_memory_to_file(["uses ruff"])

    text = path.read_text(encoding="utf-8")
    assert "Deploy on Fridays only." in text
    assert "- uses pytest" in text and "- uses ruff" in text
    assert text.index("- uses ruff") < text.index("## My notes")


def test_a_huge_page_is_refused_before_reading_it():
    from joshu.tools.web_fetch import MAX_DOWNLOAD_BYTES, fetch_url

    response = MagicMock(
        status_code=200,
        headers={"content-type": "text/html", "content-length": str(MAX_DOWNLOAD_BYTES + 1)},
    )
    type(response).text = property(lambda self: pytest.fail("read the body"))
    with patch("joshu.tools.web_fetch._resolves_to_private", return_value=False):
        with patch("joshu.tools.web_fetch.httpx.get", return_value=response):
            result = fetch_url("https://example.com/huge")

    assert not result["success"] and "too large" in result["error"]
