"""Snapshots of the project in a hidden git repository: /rewind undoes shell changes too."""

import subprocess

import pytest
from test_agent_loop import FakeClient, call, make_agent, text

from joshu.core.config import get_config_manager
from joshu.core.shadow_checkpoints import ShadowRepo
from joshu.tools import filesystem_tools


@pytest.fixture
def repo(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=project, check=True)
    (project / ".gitignore").write_text("build/\n", encoding="utf-8")
    (project / "a.txt").write_text("one", encoding="utf-8")
    filesystem_tools.set_workspace_root(project)
    get_config_manager().set("shadow_checkpoints", True)
    yield project
    filesystem_tools._workspace_root = None


def test_snapshot_and_restore_bring_back_changed_added_and_deleted_files(repo):
    shadow = ShadowRepo.for_project(repo)
    sha = shadow.snapshot("before")

    (repo / "a.txt").write_text("two", encoding="utf-8")
    (repo / "new.txt").write_text("new", encoding="utf-8")
    (repo / ".gitignore").unlink()

    changed = shadow.restore(sha)

    assert (repo / "a.txt").read_text(encoding="utf-8") == "one"
    assert not (repo / "new.txt").exists()
    assert (repo / ".gitignore").exists()
    assert {p.name for p in changed} == {"a.txt", "new.txt", ".gitignore"}


def test_ignored_files_are_left_alone(repo):
    shadow = ShadowRepo.for_project(repo)
    sha = shadow.snapshot("before")
    (repo / "build").mkdir()
    (repo / "build" / "out.bin").write_text("x", encoding="utf-8")

    shadow.restore(sha)

    assert (repo / "build" / "out.bin").exists()


def test_the_shadow_repository_is_outside_the_project_and_its_git(repo):
    shadow = ShadowRepo.for_project(repo)
    shadow.snapshot("before")

    assert repo not in shadow.git_dir.parents
    status = subprocess.run(
        ["git", "status", "--porcelain"], cwd=repo, capture_output=True, text=True
    ).stdout
    assert "joshu" not in status
    log = subprocess.run(["git", "log", "--oneline"], cwd=repo, capture_output=True, text=True)
    assert log.stdout.strip() == ""  # the project's own history is untouched


def test_no_shadow_outside_a_git_repository(tmp_path):
    assert ShadowRepo.for_project(tmp_path) is None


def test_rewind_undoes_a_shell_change_and_survives_a_resume(repo):
    client = FakeClient(
        [
            call(
                "run_shell_command",
                command="python -c \"open('a.txt','w').write('shell')\"",
            ),
            text("done"),
        ]
    )
    from joshu.core.permissions import PermissionMode

    agent = make_agent(client, mode=PermissionMode.BYPASS, cwd=repo)
    agent.run("change a.txt with python")
    assert (repo / "a.txt").read_text(encoding="utf-8") == "shell"

    snapshots = dict(agent.shadow_snapshots)
    resumed = make_agent(FakeClient([]), cwd=repo)
    resumed.restore(
        {"id": agent.session_id, "messages": agent.messages[1:], "shadow_snapshots": snapshots}
    )
    result = resumed.rewind(1)

    assert (repo / "a.txt").read_text(encoding="utf-8") == "one"
    assert result is not None and any(p.name == "a.txt" for p in result.files)


def test_snapshots_can_be_turned_off(repo):
    get_config_manager().set("shadow_checkpoints", False)
    agent = make_agent(FakeClient([text("hi")]), cwd=repo)

    agent.run("hello")

    assert agent.shadow_snapshots == {}


def test_rewind_reports_the_restore_point(repo):
    from joshu.core.permissions import PermissionMode

    agent = make_agent(FakeClient([text("ok")]), mode=PermissionMode.BYPASS, cwd=repo)
    agent.run("hello")
    (repo / "a.txt").write_text("changed later", encoding="utf-8")

    result = agent.rewind(1)

    assert result.restore_point
    assert (repo / "a.txt").read_text(encoding="utf-8") == "one"
