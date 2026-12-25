"""Tests for Phase 1 config unification, provider fields, frontmatter, and atomic fs utils."""

from __future__ import annotations

import ast
import json
import os
from dataclasses import fields
from pathlib import Path

import pytest
import yaml

from joshu.core import config as config_module
from joshu.core import plugins
from joshu.core.config import (
    DEFAULT_CONFIG,
    ConfigManager,
    JoshuConfig,
    _coerce_config_value,
    managed_settings_path,
    user_config_path,
)
from joshu.core.frontmatter import parse_frontmatter
from joshu.core.fs_atomic import atomic_write_json, is_within_dir
from joshu.core.providers import _PROVIDER_FIELDS, Provider


def _make_dir_link(link_path: Path, target_path: Path) -> None:
    try:
        link_path.symlink_to(target_path, target_is_directory=True)
    except OSError:
        import _winapi

        _winapi.CreateJunction(str(target_path), str(link_path))


# ------------------------------------------------------ config single-source


def test_default_config_derived_from_joshu_config():
    instance_dict = JoshuConfig().to_dict()
    assert DEFAULT_CONFIG == instance_dict
    assert set(DEFAULT_CONFIG) == {f.name for f in fields(JoshuConfig)}
    assert DEFAULT_CONFIG["request_timeout"] == 120.0
    assert isinstance(DEFAULT_CONFIG["request_timeout"], float)


def test_provider_fields_derived_from_provider_dataclass():
    expected = {f.name for f in fields(Provider) if f.name != "name"}
    assert _PROVIDER_FIELDS == expected
    assert "name" not in _PROVIDER_FIELDS


def test_from_dict_does_not_mutate_caller_dict():
    raw = {
        "max_tokens": 4096,
        "request_timeout": 60,
        "ide_integration": True,
        "temperature": "not-a-float",
        "extra_unknown": "keep-me",
    }
    snapshot = dict(raw)

    cfg = JoshuConfig.from_dict(raw)

    assert raw == snapshot
    assert cfg.max_tokens == 4096
    assert cfg.request_timeout == 60.0
    assert isinstance(cfg.request_timeout, float)
    assert cfg.ide_integration == "true"
    assert cfg.temperature == DEFAULT_CONFIG["temperature"]


@pytest.mark.parametrize(
    "raw, expected_valid, expected_val",
    [
        (True, True, "true"),
        (False, True, "false"),
        ("auto", True, "auto"),
        ("  AUTO  ", True, "auto"),
        ("true", True, "true"),
        ("FALSE", True, "false"),
        ("on", True, "true"),
        ("Off", True, "false"),
        ("maybe", False, "maybe"),
        (123, False, 123),
        (None, False, None),
    ],
)
def test_coerce_ide_integration(raw, expected_valid, expected_val):
    valid, coerced = _coerce_config_value("ide_integration", raw)
    assert valid is expected_valid
    assert coerced == expected_val


@pytest.mark.parametrize(
    "raw, expected_valid, expected_val",
    [
        (60, True, 60.0),
        (120.5, True, 120.5),
        (0, True, 0.0),
        (True, False, True),
        (False, False, False),
        ("60", False, "60"),
        (None, False, None),
    ],
)
def test_coerce_request_timeout(raw, expected_valid, expected_val):
    valid, coerced = _coerce_config_value("request_timeout", raw)
    assert valid is expected_valid
    assert coerced == expected_val
    if expected_valid:
        assert isinstance(coerced, float)


def test_config_manager_set_rebuilds_layers(tmp_path, monkeypatch):
    install = tmp_path / "install.yaml"
    monkeypatch.setattr(config_module, "install_config_path", lambda: install)

    project = tmp_path / "project"
    (project / ".joshu").mkdir(parents=True)
    monkeypatch.chdir(project)

    user_cfg = user_config_path()
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        yaml.safe_dump({"trusted_projects": [str(project)], "max_tokens": 2000}),
        encoding="utf-8",
    )
    (project / ".joshu" / "config.yaml").write_text(
        yaml.safe_dump({"max_tokens": 4096}),
        encoding="utf-8",
    )
    managed = managed_settings_path()
    managed.parent.mkdir(parents=True, exist_ok=True)
    managed.write_text(
        yaml.safe_dump({"permissions": {"deny": ["run_shell_command(rm *)"]}}),
        encoding="utf-8",
    )

    manager = ConfigManager()
    assert manager.get("max_tokens") == 4096

    # Updating a user-layer key still respects the higher-precedence trusted project layer
    assert manager.set("max_tokens", 1500) is True
    assert manager._user_data["max_tokens"] == 1500
    assert manager.get("max_tokens") == 4096

    # Updating a non-overridden key takes effect immediately
    assert manager.set("ide_integration", False) is True
    assert manager.get("ide_integration") == "false"

    # Managed permission rules stay merged after set()
    assert manager.set("permissions", {"allow": ["read_file"], "deny": []}) is True
    assert manager.get("permissions")["deny"] == ["run_shell_command(rm *)"]
    assert manager.get("permissions")["allow"] == ["read_file"]


def test_config_manager_single_file_set(tmp_path):
    cfg_path = tmp_path / "single.yaml"
    manager = ConfigManager(str(cfg_path))
    assert manager.set("request_timeout", 45) is True
    assert manager.get("request_timeout") == 45.0
    assert isinstance(manager.get("request_timeout"), float)


# --------------------------------------------------------------- frontmatter


def test_parse_frontmatter_standard_and_edge_cases():
    meta, body = parse_frontmatter(
        '---\nname: demo\ndescription: "Has: colon"\ntags: [a, b]\n---\nHello world.\n'
    )
    assert meta == {"name": "demo", "description": "Has: colon", "tags": ["a", "b"]}
    assert body == "Hello world.\n"

    # No frontmatter
    assert parse_frontmatter("Just plain markdown.") == ({}, "Just plain markdown.")

    # Unclosed delimiter
    assert parse_frontmatter("---\nname: broken\nno closing") == (
        {},
        "---\nname: broken\nno closing",
    )

    # Empty frontmatter
    assert parse_frontmatter("---\n---\nBody") == ({}, "Body")
    assert parse_frontmatter("---\n\n---\nBody") == ({}, "Body")

    # CRLF line endings
    meta_crlf, body_crlf = parse_frontmatter("---\r\ndescription: Win\r\n---\r\nLine 1\r\n")
    assert meta_crlf == {"description": "Win"}
    assert body_crlf == "Line 1\r\n"


def test_parse_frontmatter_invalid_yaml_fallback_vs_strict():
    bad = "---\ndescription: Review: all bugs # comment\ntools: read_file\n---\nPrompt body."
    meta, body = parse_frontmatter(bad)
    assert meta == {"description": "Review: all bugs", "tools": "read_file"}
    assert body == "Prompt body."

    with pytest.raises(yaml.YAMLError):
        parse_frontmatter(bad, strict=True)

    non_mapping = "---\n- a\n- b\n---\nBody."
    with pytest.raises(yaml.YAMLError):
        parse_frontmatter(non_mapping, strict=True)
    meta_nm, body_nm = parse_frontmatter(non_mapping)
    assert meta_nm == {}
    assert body_nm == "Body."


def test_joshu_home_imported_from_paths_not_sessions():
    import joshu.core.custom_commands as custom_commands
    import joshu.core.sessions as sessions
    import joshu.core.subagents as subagents
    from joshu.core.paths import joshu_home as paths_joshu_home

    assert sessions.joshu_home is paths_joshu_home

    for mod in (custom_commands, subagents):
        tree = ast.parse(Path(mod.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "joshu.core.sessions":
                imported = [alias.name for alias in node.names]
                assert "joshu_home" not in imported


# ----------------------------------------------------------------- fs_atomic


def test_atomic_write_json_writes_and_retries_permission_error(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "state.json"
    atomic_write_json(target, {"hello": "café", "n": 1})
    assert json.loads(target.read_text(encoding="utf-8")) == {"hello": "café", "n": 1}
    assert list(target.parent.glob("*.tmp")) == []

    # Simulate two transient PermissionErrors before succeeding
    real_replace = os.replace
    calls = {"count": 0}

    def flaky_replace(src, dst):
        calls["count"] += 1
        if calls["count"] < 3:
            raise PermissionError("locked by reader")
        return real_replace(src, dst)

    monkeypatch.setattr("joshu.core.fs_atomic.os.replace", flaky_replace)
    atomic_write_json(target, {"n": 2}, retries=5, retry_delay=0.0)
    assert calls["count"] == 3
    assert json.loads(target.read_text(encoding="utf-8")) == {"n": 2}
    assert list(target.parent.glob("*.tmp")) == []


def test_atomic_write_json_cleans_up_temp_file_on_exhausted_retries(tmp_path, monkeypatch):
    target = tmp_path / "fail.json"

    def always_locked(src, dst):
        raise PermissionError("permanently locked")

    monkeypatch.setattr("joshu.core.fs_atomic.os.replace", always_locked)
    with pytest.raises(PermissionError):
        atomic_write_json(target, {"x": 1}, retries=2, retry_delay=0.0)
    assert list(tmp_path.glob("*.tmp")) == []


def test_is_within_dir(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    sibling = tmp_path / "root_other"
    sibling.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    assert is_within_dir(root, root) is True
    assert is_within_dir(root / "sub" / "file.txt", root) is True
    assert is_within_dir(root / ".." / "outside" / "file.txt", root) is False
    assert is_within_dir(sibling / "file.txt", root) is False

    escape = root / "escape"
    _make_dir_link(escape, outside)
    assert is_within_dir(escape, root) is False


def test_plugin_install_skips_links_escaping_plugin_dir(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("JOSHU_HOME", str(home))

    outside = tmp_path / "outside_secrets"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    src = tmp_path / "my-plugin"
    src.mkdir()
    (src / "joshu-plugin.yaml").write_text(
        "name: my-plugin\nversion: 1.0.0\ndescription: Test plugin\n",
        encoding="utf-8",
    )
    (src / "notes.txt").write_text("safe", encoding="utf-8")
    _make_dir_link(src / "escape", outside)

    # Also test safe internal link stays intact when symlinks/junctions work
    inside_dir = src / "inner"
    inside_dir.mkdir()
    (inside_dir / "ok.txt").write_text("ok", encoding="utf-8")

    installed = plugins.install(str(src))
    assert (installed.path / "notes.txt").read_text(encoding="utf-8") == "safe"
    assert (installed.path / "inner" / "ok.txt").read_text(encoding="utf-8") == "ok"
    assert not (installed.path / "escape").exists()
    assert not (installed.path / "escape").is_symlink()
