"""
Custom status line: the output of a command you choose, shown under the input.

Set it with `/statusline <command>` (the `statusline` setting). The command gets
a JSON object on stdin (model, cwd, mode, session_id, theme) and its first
line of output is shown at the right of the hint line. It runs at most every
few seconds, with a short timeout, so a slow command can't stall typing.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

REFRESH_SECONDS = 5.0
TIMEOUT_SECONDS = 1.0
MAX_CHARS = 120
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def _app_is_running() -> bool:
    """True while a prompt_toolkit Application is actively running."""
    try:
        from prompt_toolkit.application.current import get_app_or_none

        app = get_app_or_none()
        return bool(app is not None and app.is_running)
    except Exception:
        return False


def _invalidate_app() -> None:
    """Ask the active prompt_toolkit Application to redraw, if one is running."""
    try:
        from prompt_toolkit.application.current import get_app_or_none

        app = get_app_or_none()
        if app is not None and app.is_running:
            app.invalidate()
    except Exception:
        pass


class StatusLine:
    """Runs the status line command and caches its output without blocking the UI."""

    def __init__(self, refresh: float = REFRESH_SECONDS, timeout: float = TIMEOUT_SECONDS):
        self.refresh = refresh
        self.timeout = timeout
        self._command: Optional[str] = None
        self._text = ""
        self._at = 0.0
        self._lock = threading.Lock()
        self._refreshing = False
        self._generation = 0

    def text(
        self,
        command: Optional[str],
        context: Dict[str, Any],
        *,
        blocking: Optional[bool] = None,
    ) -> str:
        """The status line for `command` ("" when unset or failing).

        Returns cached text immediately while a prompt_toolkit app is running
        (or after the first load) and refreshes stale values on a background
        thread (at most one in flight at a time).
        """
        if not command:
            return ""
        now = time.monotonic()
        with self._lock:
            if command == self._command and now - self._at < self.refresh:
                return self._text
            is_first = command != self._command
            sync = blocking if blocking is not None else (is_first and not _app_is_running())
            if sync:
                self._command = command
                self._at = now
                generation = self._generation
                ctx_copy = dict(context)
            else:
                if is_first:
                    self._command = command
                    self._text = ""
                    self._at = 0.0
                    self._generation += 1
                cached = self._text
                if not self._refreshing:
                    self._refreshing = True
                    generation = self._generation
                    ctx_copy = dict(context)
                    threading.Thread(
                        target=self._refresh_worker,
                        args=(command, ctx_copy, generation),
                        name="joshu-statusline",
                        daemon=True,
                    ).start()
                return cached

        result = run_statusline(command, ctx_copy, self.timeout)
        with self._lock:
            if self._generation == generation and self._command == command:
                self._text = result
                self._at = time.monotonic()
        return result

    def _refresh_worker(self, command: str, context: Dict[str, Any], generation: int) -> None:
        result = ""
        try:
            result = run_statusline(command, context, self.timeout)
        finally:
            changed = False
            with self._lock:
                self._refreshing = False
                if self._generation == generation and self._command == command:
                    changed = result != self._text
                    self._text = result
                    self._at = time.monotonic()
            if changed:
                _invalidate_app()

    def reset(self) -> None:
        with self._lock:
            self._command = None
            self._text = ""
            self._at = 0.0
            self._generation += 1


def run_statusline(command: str, context: Dict[str, Any], timeout: float = TIMEOUT_SECONDS) -> str:
    try:
        result = subprocess.run(
            command,
            shell=True,
            input=json.dumps(context),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"Status line command failed: {e}")
        return ""
    lines = [line for line in _ANSI.sub("", result.stdout).splitlines() if line.strip()]
    if not lines:
        return ""
    text = " ".join(lines[0].split())
    return text if len(text) <= MAX_CHARS else text[: MAX_CHARS - 1] + "…"
