"""System notifications where the terminal has none: toast, osascript, notify-send."""

import io

import pytest
from rich.console import Console

from joshu.core.config import get_config_manager
from joshu.ui import terminal_features as tf
from joshu.ui.agent_ui import ConsoleAgentUI

real_send = tf.send_system_notification  # conftest stubs the module's copy


@pytest.fixture(autouse=True)
def plain_terminal(monkeypatch):
    for name in ("WT_SESSION", "ConEmuPID", "TERM_PROGRAM", "KITTY_WINDOW_ID"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def launched(monkeypatch):
    calls = []

    class FakePopen:
        def __init__(self, command, **options):
            calls.append((command, options))

    monkeypatch.setattr(tf.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(tf.shutil, "which", lambda name: f"/bin/{name}")
    return calls


def test_windows_toast_gets_the_message_from_the_environment(launched):
    assert real_send('Done; rm -rf / "quoted" $(x)', platform="win32")

    (command, options) = launched[0]
    assert command[0].endswith("powershell") and "-NoProfile" in command
    assert "ToastNotificationManager" in command[-1]
    assert "rm -rf" not in " ".join(command)  # never in the script's text
    assert options["env"][tf._MESSAGE_VARIABLE] == 'Done; rm -rf / "quoted" $(x)'


def test_macos_uses_osascript_with_the_message_in_the_environment(launched):
    assert real_send("Finished", platform="darwin")

    (command, options) = launched[0]
    assert command[:2] == ["osascript", "-e"]
    assert f'system attribute "{tf._MESSAGE_VARIABLE}"' in command[2]
    assert "Finished" not in command[2]
    assert options["env"][tf._MESSAGE_VARIABLE] == "Finished"


def test_linux_passes_the_message_as_an_argument(launched):
    assert real_send("Finished\nnow", platform="linux")

    (command, _) = launched[0]
    assert command[0] == "notify-send" and command[-1] == "Finished now"


def test_nothing_to_run(monkeypatch):
    monkeypatch.setattr(tf.shutil, "which", lambda name: None)

    assert tf.system_notification_command("linux") is None
    assert not real_send("x", platform="linux")


def long_request_ui():
    out = io.StringIO()
    ui = ConsoleAgentUI(Console(file=out, force_terminal=True, width=80))
    ui.begin_request()
    ui._request_started -= 60
    return ui, out


@pytest.fixture
def sent(monkeypatch):
    calls = []
    monkeypatch.setattr(tf, "send_system_notification", lambda m, **k: calls.append(m) or True)
    return calls


@pytest.mark.parametrize(
    "mode, terminal, expect_osc, expect_system",
    [
        ("auto", "WezTerm", True, False),  # the terminal can: it does
        ("auto", "", False, True),  # it can't: the system does
        ("desktop", "", False, True),  # the old name of auto
        ("terminal", "", False, False),
        ("system", "WezTerm", False, True),
        ("off", "", False, False),
    ],
)
def test_notifications_setting(monkeypatch, sent, mode, terminal, expect_osc, expect_system):
    if terminal:
        monkeypatch.setenv("TERM_PROGRAM", terminal)
    assert get_config_manager().set("notifications", mode)
    ui, out = long_request_ui()

    ui.notify("Joshu finished")

    assert ("\x1b]9;Joshu finished" in out.getvalue()) == expect_osc
    assert sent == (["Joshu finished"] if expect_system else [])


def test_quick_requests_dont_notify(sent):
    out = io.StringIO()
    ui = ConsoleAgentUI(Console(file=out, force_terminal=True, width=80))
    ui.begin_request()

    ui.notify()

    assert sent == []
