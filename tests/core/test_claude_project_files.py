"""A project's .claude/ folder: agents, skills, commands, and hooks from settings.json."""

import json

import pytest

from joshu.core.config import get_config_manager
from joshu.core.custom_commands import discover_commands
from joshu.core.skills import discover_skills
from joshu.core.subagents import discover_subagents
from joshu.hooks.dispatcher import configure_hooks_from_settings, get_hook_dispatcher
from joshu.hooks.events import HookEvent


def write(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.chdir(root)
    get_hook_dispatcher().clear()
    yield root
    get_hook_dispatcher().clear()


def test_agents_from_claude_folder_and_joshu_wins(project):
    write(project / ".claude" / "agents" / "reviewer.md", "---\ndescription: claude\n---\nP.")
    write(project / ".claude" / "agents" / "tester.md", "---\ndescription: tests\n---\nP.")
    write(project / ".joshu" / "agents" / "reviewer.md", "---\ndescription: joshu\n---\nP.")

    specs = discover_subagents(project)

    assert specs["reviewer"].description == "joshu"
    assert specs["tester"].description == "tests"
    assert specs["tester"].source == "project"


def test_skills_from_claude_folder(project):
    write(
        project / ".claude" / "skills" / "deploy" / "SKILL.md",
        "---\nname: deploy\ndescription: Deploys\n---\nSteps.",
    )

    assert "deploy" in discover_skills(project)


def test_commands_from_claude_folder(project):
    write(project / ".claude" / "commands" / "ship.md", "Ship it: $ARGUMENTS")

    assert "ship" in discover_commands(project)


def test_setting_turns_it_off(project):
    get_config_manager().set("claude_project_files", False)
    write(project / ".claude" / "agents" / "tester.md", "---\ndescription: t\n---\nP.")
    write(project / ".claude" / "commands" / "ship.md", "Ship")
    write(
        project / ".claude" / "skills" / "deploy" / "SKILL.md",
        "---\nname: deploy\ndescription: D\n---\nS.",
    )

    assert "tester" not in discover_subagents(project)
    assert "ship" not in discover_commands(project)
    assert "deploy" not in discover_skills(project)


SETTINGS = {
    "hooks": {
        "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo checked"}]}
        ]
    },
    "permissions": {"allow": ["Bash(npm test)"]},
}


def before_tool_hooks():
    return [h.command for h in get_hook_dispatcher()._hooks.get(HookEvent.BEFORE_TOOL, [])]


def test_settings_hooks_need_a_trusted_project(project):
    write(project / ".claude" / "settings.json", json.dumps(SETTINGS))

    problems = configure_hooks_from_settings({})

    assert before_tool_hooks() == []
    assert any("joshu trust" in p for p in problems)


def test_settings_hooks_of_a_trusted_project(project):
    write(project / ".claude" / "settings.json", json.dumps(SETTINGS))
    write(
        project / ".claude" / "settings.local.json",
        json.dumps({"hooks": {"PostToolUse": [{"hooks": [{"command": "echo after"}]}]}}),
    )
    get_config_manager().set("trusted_projects", [str(project)])

    assert configure_hooks_from_settings({}) == []

    assert before_tool_hooks() == ["echo checked"]
    after = get_hook_dispatcher()._hooks[HookEvent.AFTER_TOOL]
    assert [h.command for h in after] == ["echo after"]


def test_settings_found_from_a_subfolder(project, monkeypatch):
    write(project / ".claude" / "settings.json", json.dumps(SETTINGS))
    (project / "src").mkdir()
    monkeypatch.chdir(project / "src")
    get_config_manager().set("trusted_projects", [str(project)])

    configure_hooks_from_settings({})

    assert before_tool_hooks() == ["echo checked"]


def test_broken_settings_json_is_reported(project):
    write(project / ".claude" / "settings.json", "{not json")
    get_config_manager().set("trusted_projects", [str(project)])

    problems = configure_hooks_from_settings({})

    assert any("settings.json" in p for p in problems)
