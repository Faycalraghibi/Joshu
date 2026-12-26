"""Tests for non-blocking semantic memory indexing and Windows forrtl Ctrl+C guard."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from joshu.core.context_provider import ContextProvider
from joshu.core.storage import JsonFileStorage


class _SlowSemanticMemory:
    enabled = True

    def __init__(self, delay: float = 0.5) -> None:
        self.delay = delay
        self.calls: list[dict] = []
        self.started = threading.Event()
        self.release = threading.Event()

    def add_memory(self, **kwargs):
        self.started.set()
        self.release.wait(timeout=self.delay)
        self.calls.append(kwargs)
        return True


def test_add_to_history_does_not_block_on_slow_semantic_memory(tmp_path):
    storage = JsonFileStorage(tmp_path / "data.json")
    provider = ContextProvider(
        storage_backend=storage,
        conversation_log_file=tmp_path / "log.json",
    )
    slow = _SlowSemanticMemory(delay=2.0)
    provider.semantic_memory = slow

    t0 = time.perf_counter()
    provider.add_to_history("assistant", "Hello! How can I help you today?")
    elapsed_ms = (time.perf_counter() - t0) * 1000

    try:
        assert elapsed_ms < 50.0, f"add_to_history blocked for {elapsed_ms:.1f} ms"
        assert slow.started.wait(timeout=2.0), "background worker did not start"
    finally:
        slow.release.set()

    assert provider.flush_semantic_memory(timeout=2.0) is True
    assert len(slow.calls) == 1
    assert slow.calls[0]["role"] == "assistant"
    assert slow.calls[0]["content"] == "Hello! How can I help you today?"


def test_interactive_mode_multi_turn_does_not_freeze_on_slow_semantic_memory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from joshu.ui.interactive.interactive_mode import InteractiveMode

    storage = JsonFileStorage(tmp_path / "data.json")
    provider = ContextProvider(
        storage_backend=storage,
        conversation_log_file=tmp_path / "log.json",
    )
    slow = _SlowSemanticMemory(delay=2.0)
    provider.semantic_memory = slow

    im = InteractiveMode("test-model", sandbox=False, verbose=False)
    # Explicitly activate legacy ContextProvider to verify slow semantic memory never stalls turns
    im.context_provider = provider

    turn_finished_at: list[float] = []
    prompt_entered_at: list[float] = []

    fake_agent = MagicMock()
    fake_agent.permissions.mode = None
    fake_agent.background_running.return_value = []
    fake_agent.messages = []
    fake_agent.context_window = 128000

    replies = iter(["Hello! How can I help you today?", "Second response from agent!"])

    def fake_run(prompt_text, images=()):
        text = next(replies)
        turn_finished_at.append(time.perf_counter())
        return SimpleNamespace(text=text, metadata={})

    fake_agent.run.side_effect = fake_run
    fake_ui = MagicMock()
    fake_ui.todo_progress = None

    im.agent = fake_agent
    im.agent_ui = fake_ui

    inputs = iter(["hi", "second turn"])

    def fake_prompt(*args, **kwargs):
        prompt_entered_at.append(time.perf_counter())
        try:
            return next(inputs)
        except StopIteration:
            raise EOFError

    fake_session = MagicMock()
    fake_session.prompt.side_effect = fake_prompt

    with (
        patch(
            "joshu.ui.interactive.interactive_mode.PromptSession", return_value=fake_session
        ) as mock_ps_cls,
        patch("joshu.ui.key_listener.KeyListener") as mock_kl,
    ):
        mock_kl.return_value.__enter__.return_value = MagicMock(typed="")
        mock_kl.return_value.__exit__.return_value = False
        try:
            im.start()
        finally:
            slow.release.set()

    # PromptSession was created once and reused across turns
    mock_ps_cls.assert_called_once()
    # 3 prompt() calls: turn 1, turn 2, then EOFError
    assert len(prompt_entered_at) == 3
    assert len(turn_finished_at) == 2
    gap_ms = (prompt_entered_at[1] - turn_finished_at[0]) * 1000
    assert gap_ms < 150.0, f"Turn 2 prompt was delayed by {gap_ms:.1f} ms"
    assert provider.flush_semantic_memory(timeout=2.0) is True
    assert len(slow.calls) >= 2


def test_windows_disables_forrtl_console_ctrl_handler():
    env = dict(os.environ)
    env.pop("FOR_DISABLE_CONSOLE_CTRL_HANDLER", None)
    code = (
        "import os, joshu\n"
        "if os.name == 'nt':\n"
        "    assert os.environ.get('FOR_DISABLE_CONSOLE_CTRL_HANDLER') == '1', "
        "f'got {os.environ.get(\"FOR_DISABLE_CONSOLE_CTRL_HANDLER\")!r}'\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
