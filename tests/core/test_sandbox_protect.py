"""Inside the workspace, git hooks, git config and agent settings stay read-only (shell_sandbox.protect)."""

import pytest

from joshu.core.sandbox import (
    DEFAULT_PROTECTED,
    BubblewrapSandbox,
    DockerSandbox,
    SandboxSettings,
    SeatbeltSandbox,
    resolve_sandbox,
    seatbelt_string,
)


@pytest.fixture
def project(tmp_path):
    project = tmp_path / "project"
    (project / ".git" / "hooks").mkdir(parents=True)
    (project / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (project / ".joshu").mkdir()
    return project.resolve()


def pairs(argv, flag):
    return [(argv[i + 1], argv[i + 2]) for i, a in enumerate(argv) if a == flag]


def test_bubblewrap_binds_existing_ones_read_only_after_the_workspace(project):
    argv = BubblewrapSandbox(project, hide=[]).argv("ls")

    ro = pairs(argv, "--ro-bind")
    for name in (".git/hooks", ".git/config", ".joshu"):
        path = str(project / name)
        assert (path, path) in ro
        # After the writable workspace bind, so read-only wins
        assert argv.index(path) > argv.index(str(project), argv.index("--bind"))


def test_bubblewrap_covers_a_missing_settings_folder_with_a_read_only_tmpfs(project):
    argv = BubblewrapSandbox(project, hide=[]).argv("ls")

    claude = str(project / ".claude")
    assert ("--tmpfs", claude) == tuple(argv[argv.index(claude) - 1 : argv.index(claude) + 1])
    assert argv[argv.index(claude) + 1 : argv.index(claude) + 3] == ["--remount-ro", claude]


def test_bubblewrap_skips_what_has_no_parent(tmp_path):
    bare = tmp_path / "bare"
    bare.mkdir()

    argv = BubblewrapSandbox(bare, hide=[]).argv("ls")

    assert not any(".git" in a for a in argv)  # no repository: nothing to protect there


def test_seatbelt_denies_writes_existing_or_not(project):
    profile = SeatbeltSandbox(project, hide=[]).profile()

    for name, kind in (
        (".git/hooks", "subpath"),
        (".git/config", "literal"),
        (".joshu", "subpath"),
        (".claude", "subpath"),
    ):
        rule = f"(deny file-write* ({kind} {seatbelt_string(str(project / name))}))"
        assert rule in profile
        # After the allow rule: the last matching rule wins
        assert profile.index(rule) > profile.index("(allow file-write*")


def test_docker_mounts_existing_ones_read_only(project):
    argv = DockerSandbox(project).argv("ls")

    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert f"{project / '.git' / 'hooks'}:/workspace/.git/hooks:ro" in mounts
    assert f"{project / '.joshu'}:/workspace/.joshu:ro" in mounts
    assert not any(".claude" in m for m in mounts)  # missing: Docker would create it as root


def test_shell_rc_files_are_protected_when_the_workspace_is_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / ".bashrc").write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))

    argv = BubblewrapSandbox(home, hide=[]).argv("ls")

    rc = str((home / ".bashrc").resolve())
    assert (rc, rc) in pairs(argv, "--ro-bind")


def test_paths_outside_the_workspace_or_holding_it_are_left_alone(project):
    sandbox = BubblewrapSandbox(project, hide=[], protect=["../elsewhere", "..", "/"])

    assert sandbox.protected_paths() == []


def test_setting(project):
    assert SandboxSettings.from_config({}).protect == DEFAULT_PROTECTED
    assert SandboxSettings.from_config({"protect": []}).protect == []
    settings = SandboxSettings.from_config({"mode": "bubblewrap", "protect": ["build/"]})
    assert settings.protect == ["build/"]

    none = BubblewrapSandbox(project, hide=[], protect=[])
    assert str(project / ".joshu") not in none.argv("ls")
    assert "read-only" in BubblewrapSandbox(project, hide=[]).describe()
    assert "read-only" not in none.describe()


def test_resolve_passes_the_list_on(project, monkeypatch):
    monkeypatch.setattr("joshu.core.sandbox._available", lambda name: name == "docker")

    sandbox, _ = resolve_sandbox(
        SandboxSettings.from_config({"mode": "auto", "protect": [".joshu/"]}), project
    )

    assert sandbox is not None and sandbox.protect == [".joshu/"]


def test_defaults_name_the_hooks_and_settings():
    joined = " ".join(DEFAULT_PROTECTED)
    for name in (".git/hooks", ".git/config", ".joshu", ".claude", "~/.bashrc", "~/.zshrc"):
        assert name in joined
    assert all(isinstance(p, str) for p in DEFAULT_PROTECTED)
