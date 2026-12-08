"""Update check (GitHub releases, cached for a day) and joshu update."""

import json
import time

import httpx
import pytest
from typer.testing import CliRunner

from joshu.core import updates
from joshu.core.config import get_config_manager


@pytest.fixture
def github(monkeypatch):
    """Answer the releases request with `reply`; count the requests."""
    state = {"status": 200, "tag": "v9.0.0", "calls": []}

    def get(url, **kwargs):
        state["calls"].append(url)
        body = {"tag_name": state["tag"]} if state["status"] == 200 else {"message": "Not Found"}
        return httpx.Response(state["status"], json=body, request=httpx.Request("GET", url))

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(updates, "current_version", lambda: "0.4.0")
    get_config_manager().set("update_check", True)
    return state


@pytest.mark.parametrize(
    "latest, current, newer",
    [
        ("0.4.1", "0.4.0", True),
        ("v1.0.0", "0.9.9", True),
        ("0.4.0", "0.4.0", False),
        ("0.3.9", "0.4.0", False),
        ("0.10.0", "0.9.0", True),
    ],
)
def test_versions(latest, current, newer):
    assert updates.is_newer(latest, current) is newer


def test_newer_release_is_found_and_cached(github):
    assert updates.check_for_update() == "9.0.0"
    assert "releases/latest" in github["calls"][0]
    assert json.loads(updates.cache_path().read_text(encoding="utf-8"))["latest"] == "9.0.0"

    assert updates.check_for_update() == "9.0.0"
    assert len(github["calls"]) == 1  # a day hasn't passed


def test_a_day_later_it_asks_again(github):
    updates.check_for_update()
    cache = json.loads(updates.cache_path().read_text(encoding="utf-8"))
    cache["checked_at"] = time.time() - updates.CHECK_INTERVAL - 1
    updates.cache_path().write_text(json.dumps(cache), encoding="utf-8")

    updates.check_for_update()

    assert len(github["calls"]) == 2


def test_no_release_yet_means_no_update(github):
    github["status"] = 404

    assert updates.check_for_update() is None
    assert updates.update_notice() is None


def test_notice_comes_from_the_cache_without_network(github):
    updates.check_for_update()
    github["calls"].clear()

    notice = updates.update_notice()

    assert "Joshu 9.0.0 is available (you have 0.4.0)" in notice and "joshu update" in notice
    assert github["calls"] == []


def test_turned_off(github):
    updates.check_for_update()
    get_config_manager().set("update_check", False)

    assert updates.update_notice() is None
    assert updates.check_in_background() is None


def test_background_check_only_when_due(github):
    thread = updates.check_in_background()
    assert thread is not None
    thread.join(5)
    assert len(github["calls"]) == 1

    assert updates.check_in_background() is None  # checked today


@pytest.mark.parametrize(
    "kind, first",
    [("pipx", ["pipx", "upgrade", "joshu"]), ("uv", ["uv", "tool", "upgrade", "joshu"])],
)
def test_upgrade_commands(kind, first):
    assert updates.upgrade_command(kind) == first


def test_pip_upgrade_uses_this_python():
    command = updates.upgrade_command("pip")
    assert command[1:] == ["-m", "pip", "install", "--upgrade", "joshu"]


def test_source_checkout_has_no_command():
    assert updates.upgrade_command("editable") is None


def test_cli_update_check_and_source_checkout(github, monkeypatch):
    from joshu.ui.cli import app

    checked = CliRunner().invoke(app, ["update", "--check"])
    assert checked.exit_code == 0 and "9.0.0 is available" in checked.output

    monkeypatch.setattr(updates, "install_kind", lambda: "editable")
    source = CliRunner().invoke(app, ["update", "--yes"])
    assert "git pull" in source.output


def test_cli_update_runs_the_upgrade(github, monkeypatch):
    from joshu.ui.cli import app

    ran = []
    monkeypatch.setattr(updates, "upgrade_command", lambda kind=None: ["pipx", "upgrade", "joshu"])
    monkeypatch.setattr(
        "subprocess.run",
        lambda command, **k: ran.append(command) or type("R", (), {"returncode": 0})(),
    )

    result = CliRunner().invoke(app, ["update", "--yes"])

    assert ran == [["pipx", "upgrade", "joshu"]] and result.exit_code == 0


def test_cli_update_when_current(github):
    from joshu.ui.cli import app

    github["tag"] = "v0.4.0"

    result = CliRunner().invoke(app, ["update"])

    assert "latest release" in result.output
