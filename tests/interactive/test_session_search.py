"""Finding past sessions: search_sessions, /resume <words>, joshu sessions --search."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from joshu.core.sessions import search_sessions, sessions_dir
from joshu.ui.interactive.commands import CommandHandler


def save(session_id, cwd, title, *messages, updated="2026-12-01T10:00:00"):
    directory = sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    data = {
        "id": session_id,
        "title": title,
        "cwd": str(cwd),
        "model": "m",
        "created_at": updated,
        "updated_at": updated,
        "messages": [{"role": "system", "content": "secret system words"}]
        + [{"role": r, "content": c} for r, c in messages],
    }
    (directory / f"{session_id}.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    here = tmp_path / "here"
    there = tmp_path / "there"
    here.mkdir()
    there.mkdir()
    monkeypatch.chdir(here)
    save(
        "aaaa11112222",
        here,
        "Fix the login bug",
        ("user", "the login form crashes"),
        ("assistant", "Fixed the OAuth callback in auth.py"),
        updated="2026-12-01T10:00:00",
    )
    save(
        "bbbb33334444",
        here,
        "Add dark mode",
        ("user", "dark theme please"),
        ("assistant", "Added a theme toggle"),
        updated="2026-12-02T10:00:00",
    )
    save(
        "cccc55556666",
        there,
        "Database migration",
        ("user", "migrate the OAuth tokens table"),
        ("assistant", "Done"),
        updated="2026-12-03T10:00:00",
    )
    return here, there


def test_every_word_must_appear(sessions):
    here, _ = sessions

    assert [m.info.id for m in search_sessions("oauth", here)] == ["aaaa11112222"]
    assert [m.info.id for m in search_sessions("OAuth login", here)] == ["aaaa11112222"]
    assert search_sessions("oauth theme", here) == []


def test_all_directories_newest_first(sessions):
    assert [m.info.id for m in search_sessions("oauth")] == ["cccc55556666", "aaaa11112222"]


def test_snippet_shows_where_it_was_found(sessions):
    (match,) = search_sessions("callback", sessions[0])

    assert "OAuth callback in auth.py" in match.snippet


def test_system_prompt_is_not_searched(sessions):
    assert search_sessions("secret system") == []


@pytest.fixture
def handler(sessions):
    mode = MagicMock()
    mode._show_message = MagicMock()
    mode.resume_session = MagicMock(return_value=True)
    return CommandHandler(mode), mode


def shown(mode):
    return "\n".join(str(c.args[0]) for c in mode._show_message.call_args_list)


def test_resume_with_words_lists_matches_here(handler):
    commands, mode = handler

    commands.handle_slash_command("/resume dark theme")

    assert "bbbb33334444" in shown(mode) and "aaaa11112222" not in shown(mode)
    mode.resume_session.assert_not_called()


def test_resume_searches_everywhere_when_nothing_here(handler, sessions):
    commands, mode = handler

    commands.handle_slash_command("/resume migrate")

    assert "cccc55556666" in shown(mode) and "any directory" in shown(mode)
    assert str(sessions[1]) in shown(mode)


def test_resume_with_an_id_still_resumes(handler):
    commands, mode = handler

    commands.handle_slash_command("/resume bbbb3333")

    mode.resume_session.assert_called_once_with("bbbb3333")


def test_resume_with_unknown_words(handler):
    commands, mode = handler

    commands.handle_slash_command("/resume kubernetes")

    assert "No saved session mentions 'kubernetes'" in shown(mode)


def test_cli_sessions_search(sessions):
    from joshu.ui.cli import app

    result = CliRunner().invoke(app, ["sessions", "--search", "oauth", "--all"])

    assert result.exit_code == 0, result.output
    assert "aaaa11112222" in result.output and "cccc55556666" in result.output
    assert "bbbb33334444" not in result.output
    assert Path.cwd() == sessions[0]
