"""
What the terminal Joshu runs in can do beyond plain text: desktop
notifications and a progress indicator (taskbar / tab), both through OSC
escape sequences that other terminals ignore.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import List, Mapping, Optional

# Terminals that turn OSC 9 into a desktop notification
_OSC9_NOTIFY = {"iTerm.app", "WezTerm", "ghostty"}


def _program(env: Mapping[str, str]) -> str:
    return env.get("TERM_PROGRAM", "")


def notification_sequence(message: str, env: Optional[Mapping[str, str]] = None) -> str:
    """Escape sequence that shows `message` as a desktop notification, or "" if unsupported."""
    env = os.environ if env is None else env
    message = " ".join(message.split()).replace("\x07", "").replace("\x1b", "")
    if env.get("KITTY_WINDOW_ID"):
        return f"\x1b]99;;{message}\x1b\\"
    if _program(env) in _OSC9_NOTIFY:
        return f"\x1b]9;{message}\x07"
    return ""


NOTIFY_TITLE = "Joshu"
# The message reaches the scripts through the environment, never their text
_MESSAGE_VARIABLE = "JOSHU_NOTIFY_MESSAGE"
# Windows PowerShell's app id: a toast needs one, and this one is registered
_POWERSHELL_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
_WINDOWS_TOAST = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
    "ContentType = WindowsRuntime] > $null; "
    "$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent("
    "[Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
    "$text = $xml.GetElementsByTagName('text'); "
    f"$text.Item(0).AppendChild($xml.CreateTextNode('{NOTIFY_TITLE}')) > $null; "
    f"$text.Item(1).AppendChild($xml.CreateTextNode($env:{_MESSAGE_VARIABLE})) > $null; "
    "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("
    f"'{_POWERSHELL_APP_ID}').Show([Windows.UI.Notifications.ToastNotification]::new($xml))"
)


def system_notification_command(platform: Optional[str] = None) -> Optional[List[str]]:
    """The command that shows a system notification here, or None if there is none."""
    platform = platform or sys.platform
    if platform == "win32":
        shell = shutil.which("powershell") or shutil.which("powershell.exe")
        if shell:
            return [shell, "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_TOAST]
    elif platform == "darwin":
        if shutil.which("osascript"):
            script = (
                f'display notification (system attribute "{_MESSAGE_VARIABLE}") '
                f'with title "{NOTIFY_TITLE}"'
            )
            return ["osascript", "-e", script]
    elif shutil.which("notify-send"):
        return ["notify-send", "--app-name", NOTIFY_TITLE, NOTIFY_TITLE]
    return None


def send_system_notification(message: str, platform: Optional[str] = None) -> bool:
    """Show `message` as a system notification without waiting for it; False if unavailable."""
    command = system_notification_command(platform)
    if command is None:
        return False
    message = " ".join(message.split())[:200]
    if command[0] == "notify-send":
        command = [*command, message]  # an argument: no shell involved
    env = {**os.environ, _MESSAGE_VARIABLE: message}
    options = {}
    if (platform or sys.platform) == "win32":
        options["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **options,
        )
    except OSError:
        return False
    return True


def supports_progress(env: Optional[Mapping[str, str]] = None) -> bool:
    """True in terminals that show OSC 9;4 progress (Windows Terminal, ConEmu, Ghostty, WezTerm)."""
    env = os.environ if env is None else env
    return bool(
        env.get("WT_SESSION") or env.get("ConEmuPID") or _program(env) in ("ghostty", "WezTerm")
    )


PROGRESS_BUSY = "\x1b]9;4;3;0\x07"  # indeterminate
PROGRESS_CLEAR = "\x1b]9;4;0;0\x07"
