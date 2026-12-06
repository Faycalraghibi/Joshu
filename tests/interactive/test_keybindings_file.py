"""~/.joshu/keybindings.json rebinds actions in both interfaces; Alt+V in the full screen UI."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

pytest.importorskip("prompt_toolkit")

from prompt_toolkit import PromptSession  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402

from joshu.ui.interactive import key_config, keybindings  # noqa: E402
from joshu.ui.interactive.key_config import (  # noqa: E402
    describe,
    load_keybindings,
    parse_keys,
)

F6 = "\x1b[17~"


@pytest.fixture
def key_file(tmp_path, monkeypatch):
    path = tmp_path / "keybindings.json"
    monkeypatch.setattr(key_config, "keybindings_path", lambda: path)
    return path


@pytest.fixture
def fake_paste(monkeypatch):
    pasted_into = []

    def paste(buffer):
        pasted_into.append(buffer)
        try:
            buffer.insert_text("[img]")
        except RuntimeError:
            pass  # the full screen UI's buffer completes as you type: needs a running app
        return ""

    monkeypatch.setattr(keybindings, "paste_image_into", paste)
    return pasted_into


def ask(keys):
    mode = SimpleNamespace(vim_enabled=False, notice="", cycle_mode=lambda: "plan")
    with create_pipe_input() as pipe:
        pipe.send_text(keys)
        session = PromptSession(
            input=pipe, output=DummyOutput(), key_bindings=keybindings.create_key_bindings(mode)
        )
        return session.prompt("> "), mode


@pytest.mark.parametrize(
    "text, label",
    [
        ("ctrl+g", "Ctrl+G"),
        ("alt+v", "Alt+V"),
        ("alt+enter", "Alt+Enter"),
        ("shift+tab", "Shift+Tab"),
        ("ctrl+x ctrl+e", "Ctrl+X Ctrl+E"),
        ("F6", "F6"),
        ("c-o", "Ctrl+O"),
    ],
)
def test_keys_are_parsed_and_described(text, label):
    assert describe(parse_keys(text)) == label


@pytest.mark.parametrize("text", ["hyper+x", "ctrl+", "zzz", ""])
def test_bad_keys(text):
    with pytest.raises(ValueError):
        parse_keys(text)


def test_without_a_file_the_defaults_apply(key_file):
    bindings, problems = load_keybindings()

    assert problems == []
    assert [describe(k) for k in bindings["paste_image"]] == ["Alt+V"]


def test_the_file_rebinds_unbinds_and_reports_problems(key_file):
    key_file.write_text(
        json.dumps(
            {
                "paste_image": ["f6", "ctrl+x ctrl+v"],
                "clear_screen": None,
                "editor": "hyper+e",
                "launch_rockets": "ctrl+r",
            }
        ),
        encoding="utf-8",
    )

    bindings, problems = load_keybindings()

    assert [describe(k) for k in bindings["paste_image"]] == ["F6", "Ctrl+X Ctrl+V"]
    assert bindings["clear_screen"] == []
    assert [describe(k) for k in bindings["editor"]] == ["Ctrl+G"]  # kept: its key was bad
    assert any("hyper" in p for p in problems)
    assert any("launch_rockets" in p for p in problems)


def test_invalid_json_keeps_the_defaults(key_file):
    key_file.write_text("{not json", encoding="utf-8")

    bindings, problems = load_keybindings()

    assert problems and bindings["editor"]


def test_prompt_uses_the_rebound_key(key_file, fake_paste):
    assert ask("\x1bv\r")[0] == "[img]"  # Alt+V by default

    key_file.write_text(json.dumps({"paste_image": "f6"}), encoding="utf-8")

    assert ask(F6 + "\r")[0] == "[img]"
    assert ask("\x1bv\r")[0] == "v"  # Alt+V no longer pastes: Esc, then a plain v


def test_problems_show_as_a_notice(key_file):
    key_file.write_text(json.dumps({"nope": "f6"}), encoding="utf-8")

    _, mode = ask("\r")

    assert "keybindings.json" in mode.notice and "nope" in mode.notice


def test_full_screen_ui_binds_alt_v_and_the_file(key_file, fake_paste, tmp_path, monkeypatch):
    from joshu.ui.interactive import InteractiveMode
    from joshu.ui.interactive.tui import ResponsiveTUI

    key_file.write_text(json.dumps({"editor": "f6"}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("claude-sonnet-4-5", sandbox=False, verbose=False)
    tui = ResponsiveTUI(mode, cwd=tmp_path, color_system=None)
    tui.invalidate = lambda: None  # no running app

    bound = {
        tuple(str(getattr(k, "value", k)) for k in b.keys): b for b in tui.key_bindings.bindings
    }
    assert ("f6",) in bound and ("c-g",) not in bound
    bound[("escape", "v")].handler(SimpleNamespace())

    assert fake_paste == [tui.input_buffer]
