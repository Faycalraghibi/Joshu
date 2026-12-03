"""Tests for Round 2 UI latency fixes: completer git fast-path, render_diff, PromptSession reuse, history cap, ShellViewer cache."""

from __future__ import annotations

import io
import json
import subprocess
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console

from joshu.ui import agent_ui
from joshu.ui.agent_ui import ConsoleAgentUI, Diff, render_diff
from joshu.ui.interactive.completers import JoshuCompleter, list_project_files
from joshu.ui.interactive.history import JsonHistory
from joshu.ui.shell_viewer import ShellViewer

pytest.importorskip("prompt_toolkit")


# ------------------------------------------- 1. Completer git fast-path + warm-up


def test_list_project_files_uses_git_ls_files_in_git_repo(tmp_path, monkeypatch):
    called = []

    def fake_run(cmd, **kwargs):
        called.append(cmd)
        return SimpleNamespace(returncode=0, stdout="src/app.py\nREADME.md\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    files = list_project_files(tmp_path)
    assert files == ["README.md", "src/app.py"]
    assert called and called[0][:2] == ["git", "ls-files"]


def test_completer_warm_up_in_background_populates_index(tmp_path):
    (tmp_path / "alpha.py").write_text("x = 1\n", encoding="utf-8")
    completer = JoshuCompleter({}, root=tmp_path)
    assert completer._file_index is None

    completer.warm_up_in_background()
    deadline = time.monotonic() + 2.0
    while completer._file_index is None:
        assert time.monotonic() < deadline, "warm_up_in_background did not populate _file_index"
        time.sleep(0.01)

    assert completer._match_files("alp") == ["alpha.py"]


# ------------------------------------------- 2. render_diff theme hoist + cap


def test_render_diff_calls_current_theme_once_not_per_line(monkeypatch):
    calls = 0
    real_theme = agent_ui.current_theme

    def counting_theme(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_theme(*args, **kwargs)

    monkeypatch.setattr(agent_ui, "current_theme", counting_theme)

    diff = "@@ -1,50 +1,50 @@\n" + "\n".join(
        f"+add_{i}" if i % 2 == 0 else f"-rem_{i}" for i in range(50)
    )
    render_diff(diff, 50)
    assert calls == 1


def test_show_expanded_caps_huge_diff():
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=100, color_system=None)
    ui = ConsoleAgentUI(console)
    big_diff = "@@ -1,600 +1,600 @@\n" + "\n".join(f"+line_{i}" for i in range(600))
    ui.expandable = [("Update(big.py)", Diff(big_diff))]

    ui.show_expanded()
    out = buf.getvalue()
    assert "+ line_0" in out
    assert "… +200 lines" in out
    assert "+ line_599" not in out


# ------------------------------------------- 3. PromptSession reuse + history cap


def test_interactive_mode_reuses_prompt_session_across_turns(tmp_path, monkeypatch):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput
    from prompt_toolkit.shortcuts import PromptSession

    from joshu.ui.interactive import InteractiveMode
    from joshu.ui.interactive import interactive_mode as im_mod

    monkeypatch.chdir(tmp_path)
    with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
        mode = InteractiveMode("test-model", sandbox=False, verbose=False)
    mode._show_message = MagicMock()
    mode._start_background_work = MagicMock()

    created = []
    real_session = PromptSession

    def tracking_session(*args, **kwargs):
        inst = real_session(*args, **kwargs)
        created.append(inst)
        return inst

    monkeypatch.setattr(im_mod, "PromptSession", tracking_session)

    seen = []

    def handle(text):
        seen.append(text)
        return len(seen) < 2

    mode._handle_user_input = handle
    with create_pipe_input() as pipe:
        pipe.send_text("first\rsecond\r")
        with create_app_session(input=pipe, output=DummyOutput()):
            mode.start()

    assert seen == ["first", "second"]
    assert len(created) == 1


def test_json_history_caps_entries_on_disk(tmp_path):
    history_path = tmp_path / "input_history.json"
    history = JsonHistory(storage_path=history_path, max_entries=5)

    for i in range(10):
        history.store_string(f"cmd-{i}")

    raw = json.loads(history_path.read_text(encoding="utf-8"))
    entries = raw.get("entries", raw) if isinstance(raw, dict) else raw
    assert len(entries) == 5
    commands = [e["data"]["command"] for e in entries]
    assert commands == [f"cmd-{i}" for i in range(5, 10)]


# ------------------------------------------- 4. ShellViewer log read cache


def test_shell_viewer_caches_unchanged_log_reads(tmp_path, monkeypatch):
    from joshu.ui import shell_viewer

    log = tmp_path / "bg.log"
    log.write_text("line 1\nline 2\n", encoding="utf-8")

    proc = SimpleNamespace(
        process_id="bash_1",
        command="pytest",
        started_at=datetime.now().isoformat(),
        process=SimpleNamespace(poll=lambda: None),
        log_path=log,
        read_offset=0,
    )

    calls = 0
    real_peek = shell_viewer.peek_process_output

    def counting_peek(info, *args, **kwargs):
        nonlocal calls
        calls += 1
        return real_peek(info, *args, **kwargs)

    monkeypatch.setattr(shell_viewer, "peek_process_output", counting_peek)

    viewer = ShellViewer(lambda: [proc])
    viewer.enter()

    for _ in range(5):
        out = "".join(t for _, t in viewer.render(100, 20))
        assert "line 2" in out
    assert calls == 1

    # Appending to the log changes size/mtime -> cache invalidates and re-reads
    log.write_text("line 1\nline 2\nline 3\n", encoding="utf-8")
    out2 = "".join(t for _, t in viewer.render(100, 20))
    assert "line 3" in out2
    assert calls == 2
