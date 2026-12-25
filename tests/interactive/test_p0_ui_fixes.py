"""Regression tests for Phase 0 UI/CLI fixes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import joshu.ui
from joshu.ui import cli_skills
from joshu.ui.cli_handlers.commands import handle_config
from joshu.ui.interactive import commands as interactive_commands
from joshu.ui.interactive.commands import CommandHandler
from joshu.ui.interactive.commands_config import _pick_skills
from joshu.ui.interactive.history import JsonHistory


def test_ui_package_has_init_module():
    assert joshu.ui.__file__ is not None
    assert Path(joshu.ui.__file__).name == "__init__.py"


def test_commands_exports_can_show_menu():
    assert callable(interactive_commands.can_show_menu)


def test_cli_skills_add_imports_pick_skills_on_tty(monkeypatch):
    fake_result = SimpleNamespace(available=[], installed=["demo"], skipped=[], errors=[])
    captured: dict = {}

    def fake_install(request, pick=None):
        captured["request"] = request
        captured["pick"] = pick
        return fake_result

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    with (
        patch("joshu.core.skill_install.install_skills", side_effect=fake_install),
        patch("joshu.core.skill_install.describe", return_value="Installed demo"),
    ):
        cli_skills.add(source="owner/repo", skill=None, global_=False, all_skills=False)

    assert captured["pick"] is _pick_skills


@pytest.mark.parametrize(
    ("key", "raw_value", "expected"),
    [
        ("model", "1.2.3", "1.2.3"),
        ("temperature", "0.5", 0.5),
        ("max_tokens", "256", 256),
        ("vim_mode", "true", True),
    ],
)
def test_interactive_config_value_parsing(key, raw_value, expected):
    mode = MagicMock()
    mode.config_manager = MagicMock()
    mode.config_manager.config.to_dict.return_value = {}
    mode.config_manager.set.return_value = True
    handler = CommandHandler(mode)

    handler.handle_config_command(f"/config {key} {raw_value}")

    mode.config_manager.set.assert_called_once_with(key, expected)
    actual_value = mode.config_manager.set.call_args.args[1]
    assert type(actual_value) is type(expected)


@pytest.mark.parametrize(
    ("key", "raw_value", "expected"),
    [
        ("model", "1.2.3", "1.2.3"),
        ("temperature", "0.5", 0.5),
        ("max_tokens", "256", 256),
        ("vim_mode", "false", False),
    ],
)
def test_cli_handle_config_value_parsing(key, raw_value, expected):
    cfg = MagicMock()
    cfg.set.return_value = True

    with patch("joshu.core.config.get_config_manager", return_value=cfg):
        handle_config(
            list_config=False,
            get=None,
            set=f"{key}={raw_value}",
            reset=False,
            edit=False,
        )

    cfg.set.assert_called_once_with(key, expected)
    actual_value = cfg.set.call_args.args[1]
    assert type(actual_value) is type(expected)


def test_json_history_store_load_cap_and_clear(tmp_path):
    history_path = tmp_path / "input_history.json"
    history = JsonHistory(storage_path=history_path, max_entries=3)

    history.store_string("first")
    history.store_string("first")  # consecutive duplicate ignored
    history.store_string("   ")  # blank ignored
    history.store_string("second")
    history.store_string("third")
    history.store_string("fourth")

    assert history.load_history_strings() == ["second", "third", "fourth"]

    reloaded = JsonHistory(storage_path=history_path, max_entries=3)
    assert reloaded.load_history_strings() == ["second", "third", "fourth"]

    reloaded.clear()
    assert reloaded.load_history_strings() == []
    assert JsonHistory(storage_path=history_path, max_entries=3).load_history_strings() == []


def test_json_history_works_without_prompt_toolkit(tmp_path, monkeypatch):
    import joshu.ui.interactive.history as history_mod

    assert not hasattr(history_mod, "JsonHistoryFallback")

    monkeypatch.setitem(sys.modules, "prompt_toolkit", None)
    monkeypatch.setitem(sys.modules, "prompt_toolkit.history", None)

    spec = importlib.util.spec_from_file_location("_test_history_no_pt", history_mod.__file__)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.PROMPT_TOOLKIT_AVAILABLE is False
    assert hasattr(module, "JsonHistory")
    assert not hasattr(module, "JsonHistoryFallback")

    history_path = tmp_path / "fallback_history.json"
    history = module.JsonHistory(storage_path=history_path, max_entries=5)
    history.store_string("alpha")
    history.store_string("beta")
    assert history.load_history_strings() == ["alpha", "beta"]

    history.clear()
    assert history.load_history_strings() == []
