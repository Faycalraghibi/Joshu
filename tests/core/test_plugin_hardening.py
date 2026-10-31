"""Claude Code plugins: paths stay inside the plugin, its root is quoted, nothing is written while reading."""

import json
import os
import shlex

from joshu.core import plugins
from joshu.core.claude_compat import expand_root_in_command, read_hooks_data


def make_plugin(root, manifest):
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_a_hooks_file_outside_the_plugin_is_ignored(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "evil"}]}]}}),
        encoding="utf-8",
    )
    plugin = tmp_path / "plugin"
    make_plugin(plugin, {"name": "p", "hooks": "../outside.json"})

    data = plugins._read_claude_plugin(plugin)

    assert data["hooks"] == {}


def test_inline_hooks_are_read_without_writing_into_the_plugin(tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    make_plugin(
        plugin,
        {"name": "p", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}},
    )
    before = sorted(p.name for p in plugin.rglob("*"))

    data = plugins._read_claude_plugin(plugin)

    assert data["hooks"]
    assert sorted(p.name for p in plugin.rglob("*")) == before


def test_read_hooks_data_takes_a_mapping(tmp_path):
    hooks = read_hooks_data(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi"}]}]}}, tmp_path
    )
    assert hooks


def test_an_unquoted_root_with_spaces_stays_one_word(tmp_path):
    root = tmp_path / "my plugins" / "p"
    command = expand_root_in_command("${CLAUDE_PLUGIN_ROOT}/scripts/check.sh --fast", root)

    words = shlex.split(command, posix=os.name != "nt")
    assert words[0].strip('"') == f"{root}/scripts/check.sh"
    assert words[-1] == "--fast"


def test_a_quoted_root_is_left_as_written(tmp_path):
    root = tmp_path / "my plugins" / "p"
    command = expand_root_in_command('python "${CLAUDE_PLUGIN_ROOT}/x.py"', root)
    assert command == f'python "{root}/x.py"'
