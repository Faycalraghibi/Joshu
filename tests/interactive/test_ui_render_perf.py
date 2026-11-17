"""Tests for UI rendering, @-completion, streaming Markdown, and StatusLine latency fixes."""

from __future__ import annotations

import io
import threading
import time
from unittest.mock import MagicMock, patch

from rich.console import Console

from joshu.core.llm_client import AssistantTurn
from joshu.ui import agent_ui
from joshu.ui.agent_ui import ConsoleAgentUI, _StreamView, _Working
from joshu.ui.interactive.completers import MAX_SUGGESTIONS, JoshuCompleter
from joshu.ui.interactive.statusline import StatusLine


def _terminal_ui():
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=100, color_system=None)
    return ConsoleAgentUI(console), buf


# ------------------------------------------------------------ @ completion


def test_completer_preserves_priority_order_prefix_basename_substring():
    completer = JoshuCompleter({})
    completer._files = [
        "a/b/my_foo_util.py",  # substring
        "x/y/foo_helper.py",  # basename starts with foo
        "foo/bar.py",  # full path starts with foo
        "z/foo.py",  # basename starts with foo
        "foobar.txt",  # full path starts with foo
        "other/path.py",  # no match
    ]
    assert completer._match_files("foo") == [
        "foo/bar.py",
        "foobar.txt",
        "x/y/foo_helper.py",
        "z/foo.py",
        "a/b/my_foo_util.py",
    ]


def test_completer_5000_files_fast_and_capped():
    completer = JoshuCompleter({})
    completer._files = [f"src/pkg_{i % 20}/sub_{i % 50}/service_file_{i}.py" for i in range(5000)]

    t0 = time.perf_counter()
    result = completer._match_files("s")
    elapsed_ms = (time.perf_counter() - t0) * 1000

    assert len(result) == MAX_SUGGESTIONS
    assert all(p.startswith("src/") for p in result)
    # Old O(N^2) implementation took ~470-840ms on 5000 files; O(N) stays well under 250ms even on busy CI
    assert elapsed_ms < 250.0, f"_match_files took {elapsed_ms:.1f}ms (expected < 250ms)"


# ----------------------------------------------------- streaming Markdown


def test_stream_skips_split_complete_blocks_without_newline(monkeypatch):
    ui, _ = _terminal_ui()
    ui._live = MagicMock()
    calls = 0
    real_split = agent_ui.split_complete_blocks

    def counting_split(text: str):
        nonlocal calls
        calls += 1
        return real_split(text)

    monkeypatch.setattr(agent_ui, "split_complete_blocks", counting_split)

    ui.on_text("hello")
    ui.on_text(" world")
    ui.on_text("!")
    assert calls == 0

    ui.on_text("\n")
    assert calls == 1


def test_stream_view_caches_unchanged_pending_render(monkeypatch):
    ui, _ = _terminal_ui()
    ui._live = MagicMock()
    working = _Working("Writing")
    view = _StreamView(ui, working)
    ui.on_text("Streaming **markdown** paragraph without blank line")

    calls = 0
    real_message_block = ui._message_block

    def counting_block(text: str, first: bool):
        nonlocal calls
        calls += 1
        return real_message_block(text, first=first)

    monkeypatch.setattr(ui, "_message_block", counting_block)

    for _ in range(5):
        list(ui.console.render_lines(view, ui.console.options))

    assert calls == 1

    # Appending new text invalidates the cache
    ui.on_text(" more text")
    list(ui.console.render_lines(view, ui.console.options))
    assert calls == 2


def test_stream_view_renders_open_code_fence_without_markdown_until_complete(monkeypatch):
    ui, out = _terminal_ui()
    ui._live = MagicMock()
    working = _Working("Writing")
    view = _StreamView(ui, working)

    md_calls = 0
    real_markdown = agent_ui.Markdown

    def counting_markdown(*args, **kwargs):
        nonlocal md_calls
        md_calls += 1
        return real_markdown(*args, **kwargs)

    monkeypatch.setattr(agent_ui, "Markdown", counting_markdown)

    ui.on_text("```python\ndef hello():\n    return 42\n")
    rendered = list(ui.console.render_lines(view, ui.console.options))
    plain = "\n".join("".join(seg.text for seg in line) for line in rendered)

    assert "def hello():" in plain
    assert md_calls == 0  # plain Text in Live while fence is open

    # Closing the fence and finishing the turn prints full Markdown
    ui.on_text("```\n")
    ui.on_turn_end(AssistantTurn())
    assert md_calls >= 1
    assert "def hello():" in out.getvalue()


# ------------------------------------------------ non-blocking StatusLine


def test_statusline_non_blocking_refresh_single_flight_and_invalidate():
    started = threading.Event()
    release = threading.Event()
    call_count = 0

    def slow_runner(command, context, timeout=1.0):
        nonlocal call_count
        call_count += 1
        started.set()
        release.wait(timeout=2.0)
        return "branch:main"

    fake_app = MagicMock(is_running=True)

    with (
        patch("joshu.ui.interactive.statusline.run_statusline", side_effect=slow_runner),
        patch("joshu.ui.interactive.statusline._invalidate_app", side_effect=fake_app.invalidate),
    ):
        sl = StatusLine(refresh=5.0, timeout=1.0)
        t0 = time.perf_counter()
        first = sl.text("git status", {"model": "m"}, blocking=False)
        second = sl.text("git status", {"model": "m"}, blocking=False)
        elapsed_ms = (time.perf_counter() - t0) * 1000

        assert first == ""
        assert second == ""
        assert elapsed_ms < 50.0
        assert started.wait(timeout=1.0)
        assert call_count == 1  # single-flight: second call did not spawn a second thread

        release.set()
        # Wait briefly for worker to finish and cache result
        deadline = time.monotonic() + 1.0
        while sl.text("git status", {"model": "m"}, blocking=False) != "branch:main":
            assert time.monotonic() < deadline, "StatusLine did not update from background thread"
            time.sleep(0.01)

        fake_app.invalidate.assert_called_once()


def test_statusline_ttl_expiry_returns_stale_immediately_and_refreshes_async():
    calls = 0
    release = threading.Event()

    def runner(command, context, timeout=1.0):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "v1"
        release.wait(timeout=2.0)
        return "v2"

    with patch("joshu.ui.interactive.statusline.run_statusline", side_effect=runner):
        sl = StatusLine(refresh=0.05, timeout=1.0)
        # First call without running prompt_toolkit app populates synchronously
        assert sl.text("cmd", {}) == "v1"
        time.sleep(0.06)

        # TTL expired: must return stale "v1" immediately without blocking on v2
        t0 = time.perf_counter()
        stale = sl.text("cmd", {})
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert stale == "v1"
        assert elapsed_ms < 50.0

        release.set()
        deadline = time.monotonic() + 1.0
        while sl.text("cmd", {}) != "v2":
            assert time.monotonic() < deadline, "StatusLine did not refresh to v2"
            time.sleep(0.01)


def test_statusline_reset_discards_inflight_result():
    started = threading.Event()
    release = threading.Event()

    def slow_runner(command, context, timeout=1.0):
        started.set()
        release.wait(timeout=2.0)
        return "stale-value"

    with patch("joshu.ui.interactive.statusline.run_statusline", side_effect=slow_runner):
        sl = StatusLine(refresh=5.0, timeout=1.0)
        assert sl.text("old-cmd", {}, blocking=False) == ""
        assert started.wait(timeout=1.0)
        sl.reset()
        release.set()
        time.sleep(0.05)
        assert sl._text == ""
