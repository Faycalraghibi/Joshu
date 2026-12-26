"""Responsive full-screen bottom-docked TUI built on prompt_toolkit.Application.

Layout:
  - Expanding upper viewport (`Dimension(weight=1)`): dynamically sized boxed
    mascot banner + chat transcript + live working indicator, auto-scrolling to
    the bottom as messages arrive (PageUp / PageDown to scroll history).
  - Fixed bottom input dock: full-width hairline rule, `❯ ` input buffer with
    floating completion menu, full-width hairline rule, and status bar.
"""

from __future__ import annotations

import asyncio
import ctypes
import io
import os
import re
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple, TypeVar

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import ThreadedCompleter
from prompt_toolkit.enums import EditingMode
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import (
    ANSI,
    StyleAndTextTuples,
    split_lines,
    to_formatted_text,
)
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.vi_state import InputMode
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.layout.processors import BeforeInput, Processor, Transformation
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.mouse_events import MouseEvent
from rich.console import Console, ConsoleDimensions

from joshu.ui import display
from joshu.ui.display import render_banner_ansi
from joshu.ui.interactive.actions import (
    background_shell_action,
    clear_screen_action,
    cycle_mode_action,
    open_editor_action,
    open_shell_viewer_action,
    paste_image_action,
    show_output_action,
    trigger_rewind_action,
)
from joshu.ui.interactive.prompt import PLACEHOLDER, get_style, status_bar_fragments
from joshu.ui.theme import SPINNER_FRAMES, current_theme

# OSC sequences (e.g. taskbar progress \x1b]9;4;...\x07, OSC 8 hyperlinks \x1b]8;...\x1b\\)
_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
# Non-SGR CSI sequences (e.g. cursor hide/show \x1b[?25l / \x1b[?25h, cursor motion)
_NON_SGR_CSI_RE = re.compile(r"\x1b\[[?0-9;]*[A-Za-ln-z]")


def _sanitize_ansi(text: str) -> str:
    """Strip OSC and non-SGR CSI escape sequences and normalize CR/BEL for prompt_toolkit ANSI."""
    cleaned = _OSC_RE.sub("", text)
    cleaned = _NON_SGR_CSI_RE.sub("", cleaned)
    cleaned = cleaned.replace("\r\n", "\n").replace("\r", "").replace("\x07", "")
    return cleaned


class _NoopStatus:
    """No-op Rich Status context manager while ResponsiveTUI renders its own live status."""

    def __enter__(self) -> "_NoopStatus":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def update(self, *args: Any, **kwargs: Any) -> None:
        pass

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


class _DynamicWidthConsole(Console):
    """Rich Console whose width/height dynamically track the live TUI terminal size."""

    def __init__(self, size_fn: Callable[[], Tuple[int, int]], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._size_fn = size_fn

    @property
    def size(self) -> ConsoleDimensions:
        cols, rows = self._size_fn()
        return ConsoleDimensions(max(20, cols), max(5, rows))

    @size.setter
    def size(self, new_size: ConsoleDimensions) -> None:
        self._width = new_size.width
        self._height = new_size.height

    def status(self, status: Any, *args: Any, **kwargs: Any) -> Any:
        return _NoopStatus()


class _HistoryLoadedSentinel:
    """Sentinel for Buffer._load_history_task (supports .cancel() during Buffer.reset())."""

    def cancel(self) -> None:
        pass


_HISTORY_LOADED = _HistoryLoadedSentinel()


_T = TypeVar("_T")

# Active TUI instance (used by sub-UIs that need to pause the alternate screen)
_active_tui: Optional["ResponsiveTUI"] = None


def active_tui() -> Optional["ResponsiveTUI"]:
    """Return the running ResponsiveTUI, if one is active."""
    return _active_tui


def run_in_terminal_if_tui(fn: Callable[[], _T]) -> _T:
    """Run a blocking terminal callable inside ResponsiveTUI's in_terminal() when active."""
    tui = active_tui()
    if tui is not None:
        return tui.run_in_terminal(fn)
    return fn()


def should_use_responsive_tui(prompt_is_default: bool = True) -> bool:
    """True when running interactively on a real TTY and not opted out."""
    if not prompt_is_default:
        return False
    if os.environ.get("JOSHU_SIMPLE_UI") == "1":
        return False
    try:
        return bool(sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):
        return False


class _PlaceholderProcessor(Processor):
    """Show dim placeholder text inside the input buffer when it is empty."""

    def __init__(self, text: str) -> None:
        self._text = text

    def apply_transformation(self, transformation_input) -> Transformation:
        if transformation_input.lineno == 0 and not transformation_input.document.text:
            return Transformation(
                list(transformation_input.fragments) + [("class:placeholder", self._text)]
            )
        return Transformation(transformation_input.fragments)


class _TUIConsoleSink(io.TextIOBase):
    """Thread-safe stream sink that routes Rich Console output into ResponsiveTUI."""

    def __init__(self, on_write: Callable[[str], None]) -> None:
        self._on_write = on_write

    def writable(self) -> bool:
        return True

    def isatty(self) -> bool:
        return True

    def write(self, s: str) -> int:
        if s:
            self._on_write(s)
        return len(s)

    def flush(self) -> None:
        pass


def _interrupt_thread(thread: Optional[threading.Thread]) -> None:
    """Raise KeyboardInterrupt asynchronously in a worker thread (best effort)."""
    if thread is None or not thread.is_alive() or thread.ident is None:
        return
    tid = thread.ident
    try:
        res = ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(tid), ctypes.py_object(KeyboardInterrupt)
        )
        if res > 1:
            ctypes.pythonapi.PyThreadState_SetAsyncExc(ctypes.c_ulong(tid), None)
    except Exception:
        pass


class ResponsiveTUI:
    """Full-screen responsive TUI with top mascot banner, scrolling chat, and bottom-docked input."""

    def __init__(
        self,
        interactive_mode: Any,
        *,
        cwd: Optional[Path] = None,
        color_system: Optional[str] = "truecolor",
    ) -> None:
        self.mode = interactive_mode
        self.cwd = cwd or Path.cwd()
        self._color_system = color_system
        self._lock = threading.RLock()

        # Transcript lines stored as prompt_toolkit formatted-text lines
        self._transcript_lines: List[StyleAndTextTuples] = []
        self._partial_ansi = ""
        self._scroll_offset = 0  # 0 = auto-scroll pinned to newest messages

        # Banner cache keyed by (columns, model, cwd, theme_name)
        self._banner_cache_key: Optional[Tuple[int, str, str, str]] = None
        self._banner_cache_lines: List[StyleAndTextTuples] = []

        # Worker state for running requests while keeping the input bar live
        self._busy = False
        self._busy_started = 0.0
        self._worker: Optional[threading.Thread] = None
        self._loop_timer: Optional[threading.Timer] = None
        self._in_terminal = False
        self._theme_name = current_theme().name
        self._last_cols = 80
        self._last_rows = 24

        completer = getattr(interactive_mode, "command_completer", None)
        if completer is not None:
            completer = ThreadedCompleter(completer)

        self.input_buffer = Buffer(
            history=getattr(interactive_mode, "prompt_history", None),
            completer=completer,
            complete_while_typing=True,
            enable_history_search=True,
            multiline=False,
        )
        self._sync_buffer_history()

        self._app: Optional[Application] = None
        self._sub_app: Optional[Application] = None
        self.layout = self._build_layout()
        self.key_bindings = self._build_key_bindings()

    # --------------------------------------------------------------- sizing

    def _live_size(self) -> Tuple[int, int]:
        """Current (columns, rows) from the running prompt_toolkit output."""
        app = self._app
        if app is not None:
            try:
                size = app.output.get_size()
                if size.columns > 0 and size.rows > 0:
                    self._last_cols, self._last_rows = size.columns, size.rows
                    return size.columns, size.rows
            except Exception:
                pass
        return self._last_cols, self._last_rows

    def _rule_fragments(self) -> StyleAndTextTuples:
        cols, _ = self._live_size()
        return [("class:rule", "─" * max(10, cols - 1))]

    def _status_fragments(self) -> StyleAndTextTuples:
        cols, _ = self._live_size()
        return status_bar_fragments(
            self.mode.current_mode(),
            self.mode.model_label(),
            self.mode.notice,
            self.mode.status_text(),
            self.mode.activity_text(),
            width=cols,
        )

    def _prompt_prefix(self) -> StyleAndTextTuples:
        app = self._app
        vim_normal = (
            app is not None
            and app.editing_mode == EditingMode.VI
            and app.vi_state.input_mode == InputMode.NAVIGATION
        )
        if vim_normal:
            return [("class:normal-mode", "N ")]
        if getattr(self.mode, "multiline_mode", False):
            return [("class:prompt", "… ")]
        return [("class:prompt", "❯ ")]

    # --------------------------------------------------------------- banner

    def _banner_lines(self, columns: int) -> List[StyleAndTextTuples]:
        model = self.mode.model_label()
        theme_name = current_theme().name
        key = (columns, model, str(self.cwd), theme_name)
        if key != self._banner_cache_key:
            ansi = render_banner_ansi(
                columns,
                model_name=model,
                cwd=self.cwd,
                color_system=self._color_system,
            )
            parsed = list(split_lines(to_formatted_text(ANSI(ansi))))
            # Trim trailing empty line from Console.print
            while parsed and not parsed[-1]:
                parsed.pop()
            self._banner_cache_lines = parsed
            self._banner_cache_key = key
        return self._banner_cache_lines

    # ----------------------------------------------------------- transcript

    def append_ansi(self, chunk: str) -> None:
        """Append sanitized ANSI/plain text into the scrolling chat transcript."""
        if not chunk:
            return
        cleaned = _sanitize_ansi(chunk)
        if not cleaned:
            return
        with self._lock:
            text = self._partial_ansi + cleaned
            if text.endswith("\n"):
                complete, self._partial_ansi = text[:-1], ""
            elif "\n" in text:
                complete, self._partial_ansi = text.rsplit("\n", 1)
            else:
                self._partial_ansi = text
                self.invalidate()
                return
            for line in split_lines(to_formatted_text(ANSI(complete))):
                self._transcript_lines.append(line)
        self.invalidate()

    def append_user_message(self, text: str) -> None:
        """Echo a submitted user message into the chat transcript."""
        with self._lock:
            if self._transcript_lines:
                self._transcript_lines.append([])
            for idx, line in enumerate(text.splitlines() or [""]):
                prefix = "❯ " if idx == 0 else "  "
                self._transcript_lines.append([("class:prompt", prefix), ("", line)])
            self._scroll_offset = 0
        self.invalidate()

    def clear_transcript(self) -> None:
        with self._lock:
            self._transcript_lines.clear()
            self._partial_ansi = ""
            self._scroll_offset = 0
        self.invalidate()

    def _working_lines(self) -> List[StyleAndTextTuples]:
        if not self._busy:
            return []
        elapsed = int(max(0.0, time.monotonic() - self._busy_started))
        frame = SPINNER_FRAMES[
            int((time.monotonic() - self._busy_started) * 6) % len(SPINNER_FRAMES)
        ]
        queued = len(getattr(self.mode, "queued", []) or [])
        parts = [f"{elapsed}s"]
        if queued:
            parts.append(f"{queued} queued")
        parts.append("esc to interrupt")
        return [
            [],
            [
                ("class:prompt", f"{frame} "),
                ("class:hint", f"Working… ({' · '.join(parts)})"),
            ],
        ]

    def _live_stream_lines(self, columns: int) -> List[StyleAndTextTuples]:
        """Render the agent's active streaming/thinking/spinner block in-place (not appended)."""
        agent_ui = getattr(self.mode, "agent_ui", None)
        live_view = getattr(agent_ui, "_live_view", None) if agent_ui is not None else None
        if live_view is not None:
            buf = io.StringIO()
            temp = Console(
                file=buf,
                width=max(20, columns),
                force_terminal=True,
                color_system=self._color_system,  # type: ignore[arg-type]
            )
            temp.print(live_view)
            rendered = _sanitize_ansi(buf.getvalue()).rstrip("\n")
            if rendered:
                return [[]] + list(split_lines(to_formatted_text(ANSI(rendered))))
        return self._working_lines()

    def _viewport_fragments(self) -> StyleAndTextTuples:
        cols, rows = self._live_size()
        banner = self._banner_lines(cols)
        live_lines = self._live_stream_lines(cols)
        with self._lock:
            lines: List[StyleAndTextTuples] = list(banner)
            if self._transcript_lines or self._partial_ansi or live_lines:
                lines.append([])
            lines.extend(self._transcript_lines)
            if self._partial_ansi:
                lines.extend(split_lines(to_formatted_text(ANSI(self._partial_ansi))))
            lines.extend(live_lines)

            # Reserve rows for the fixed bottom dock (top rule + input + bottom rule + status)
            input_rows = max(1, min(6, self.input_buffer.text.count("\n") + 1))
            viewport_rows = max(1, rows - (input_rows + 3))

            max_scroll = max(0, len(lines) - viewport_rows)
            self._scroll_offset = max(0, min(self._scroll_offset, max_scroll))
            if len(lines) <= viewport_rows:
                visible = lines
            else:
                end = len(lines) - self._scroll_offset
                start = max(0, end - viewport_rows)
                visible = lines[start:end]

        out: StyleAndTextTuples = []
        for idx, line in enumerate(visible):
            if idx:
                out.append(("", "\n"))
            out.extend(line)
        return out

    # --------------------------------------------------------------- layout

    def _build_layout(self) -> Layout:
        viewport_ctrl = FormattedTextControl(self._viewport_fragments, focusable=False)
        top_rule_ctrl = FormattedTextControl(self._rule_fragments, focusable=False)
        bottom_rule_ctrl = FormattedTextControl(self._rule_fragments, focusable=False)
        status_ctrl = FormattedTextControl(self._status_fragments, focusable=False)
        self._dynamic_controls = [viewport_ctrl, top_rule_ctrl, bottom_rule_ctrl, status_ctrl]

        viewport = Window(
            content=viewport_ctrl,
            height=Dimension(weight=1),
            wrap_lines=False,
            always_hide_cursor=True,
        )
        top_rule = Window(
            content=top_rule_ctrl,
            height=1,
            dont_extend_height=True,
        )
        input_window = Window(
            content=BufferControl(
                buffer=self.input_buffer,
                input_processors=[
                    BeforeInput(self._prompt_prefix),
                    _PlaceholderProcessor(PLACEHOLDER),
                ],
            ),
            height=lambda: Dimension(
                min=1,
                max=6,
                preferred=max(1, min(6, self.input_buffer.text.count("\n") + 1)),
            ),
            dont_extend_height=True,
            wrap_lines=True,
        )
        bottom_rule = Window(
            content=bottom_rule_ctrl,
            height=1,
            dont_extend_height=True,
        )
        status_bar = Window(
            content=status_ctrl,
            height=1,
            dont_extend_height=True,
        )

        body = HSplit([viewport, top_rule, input_window, bottom_rule, status_bar])
        root = FloatContainer(
            content=body,
            floats=[
                Float(
                    xcursor=True,
                    ycursor=True,
                    content=ConditionalContainer(
                        content=CompletionsMenu(max_height=8, scroll_offset=1),
                        filter=Condition(lambda: bool(self.input_buffer.complete_state)),
                    ),
                )
            ],
        )
        return Layout(root, focused_element=input_window)

    def _sync_buffer_history(self) -> None:
        """Populate input_buffer's working history lines in chronological order."""
        history = getattr(self.mode, "prompt_history", None)
        entries: List[str] = []
        if history is not None and hasattr(history, "load_history_strings"):
            try:
                entries = list(history.load_history_strings())
            except Exception:
                entries = []
        self.input_buffer._working_lines = deque([*entries, ""])
        self.input_buffer.working_index = len(entries)
        self.input_buffer._load_history_task = _HISTORY_LOADED  # type: ignore[assignment]

    def _record_and_reset_input(self, text: str) -> None:
        """Persist `text` into prompt_history, clear the input buffer, and refresh Up/Down lines."""
        history = getattr(self.mode, "prompt_history", None)
        if text and text.strip() and history is not None and hasattr(history, "store_string"):
            history.store_string(text)
        self.input_buffer.reset()
        self._sync_buffer_history()
        app = self._app
        if app is not None and app.editing_mode == EditingMode.VI:
            app.vi_state.reset()

    def sync_editing_mode(self) -> None:
        """Keep the running Application's editing mode aligned with `mode.vim_enabled`."""
        app = self._app
        if app is None:
            return
        desired = EditingMode.VI if getattr(self.mode, "vim_enabled", False) else EditingMode.EMACS
        if app.editing_mode != desired:
            app.editing_mode = desired
            app.vi_state.reset()
            self.invalidate()

    def sync_theme(self) -> None:
        """Keep the running Application's style and banner cache aligned with the current theme."""
        self._theme_name = current_theme().name
        self._banner_cache_key = None
        app = self._app
        if app is None:
            return
        new_style = get_style()
        if new_style is not None:
            app.style = new_style
        self.invalidate()

    def consume_type_ahead(self) -> bool:
        """Load pending `mode.type_ahead` (from /paste, /rewind, etc.) into the input buffer."""
        text = getattr(self.mode, "type_ahead", "") or ""
        if not text:
            return False
        self.mode.type_ahead = ""

        def _apply() -> None:
            from prompt_toolkit.document import Document

            existing = self.input_buffer.text
            combined = f"{text}{existing}" if existing else text
            self.input_buffer.set_document(
                Document(combined, cursor_position=len(combined)),
                bypass_readonly=True,
            )
            self.invalidate()

        app = self._app
        event_loop = getattr(app, "loop", None) if app is not None else None
        if app is not None and app.is_running and event_loop is not None:
            try:
                event_loop.call_soon_threadsafe(_apply)
                return True
            except Exception:
                pass
        _apply()
        return True

    def run_in_terminal(self, func: Callable[[], Any]) -> Any:
        """Suspend the full-screen TUI, run a blocking terminal prompt/callable, then resume."""
        app = self._app
        loop = getattr(app, "loop", None) if app is not None else None
        if app is None or not app.is_running or loop is None:
            return func()

        from prompt_toolkit.application.current import create_app_session, set_app
        from prompt_toolkit.application.run_in_terminal import in_terminal

        async def _run() -> Any:
            with create_app_session(input=app.input, output=app.output), set_app(app):
                app._redraw()
                async with in_terminal():
                    # Cancel any pending auto-flush timer on the suspended outer app so it
                    # cannot steal keys from the blocking terminal prompt.
                    for task in list(getattr(app, "_background_tasks", ())):
                        if getattr(task.get_coro(), "__name__", None) == "auto_flush_input":
                            task.cancel()
                    self._in_terminal = True
                    try:

                        def _invoke() -> Any:
                            with create_app_session(input=app.input, output=app.output):
                                return func()

                        return await loop.run_in_executor(None, _invoke)
                    finally:
                        self._in_terminal = False

        future = asyncio.run_coroutine_threadsafe(_run(), loop)
        return future.result()

    def run_sub_app(self, make_app: Callable[[], Application]) -> Any:
        """Suspend the full-screen TUI, create and run a nested Application, then resume."""
        app = self._app
        loop = getattr(app, "loop", None) if app is not None else None
        if app is None or not app.is_running or loop is None:
            return make_app().run()

        from prompt_toolkit.application.current import create_app_session, set_app
        from prompt_toolkit.application.run_in_terminal import in_terminal

        async def _run() -> Any:
            with create_app_session(input=app.input, output=app.output), set_app(app):
                app._redraw()
                async with in_terminal():
                    # Cancel any pending auto-flush timer on the suspended outer app so it
                    # cannot call app.input.flush_keys() and steal Esc keys from sub_app.
                    for task in list(getattr(app, "_background_tasks", ())):
                        if getattr(task.get_coro(), "__name__", None) == "auto_flush_input":
                            task.cancel()
                    sub_app = make_app()
                    self._sub_app = sub_app
                    try:
                        return await sub_app.run_async(handle_sigint=False)
                    finally:
                        self._sub_app = None

        future = asyncio.run_coroutine_threadsafe(_run(), loop)
        return future.result()

    # --------------------------------------------------------- key bindings

    def _build_key_bindings(self) -> KeyBindings:
        from . import keybindings as _kb
        from .keybindings import bind, configured_keys

        kb = KeyBindings()
        keys = configured_keys(self.mode)
        vim_enabled = Condition(lambda: bool(getattr(self.mode, "vim_enabled", False)))

        @kb.add("enter")
        def _(event):
            buf = self.input_buffer
            if buf.complete_state and buf.complete_state.current_completion is not None:
                buf.apply_completion(buf.complete_state.current_completion)
                return
            if buf.text.endswith("\\"):
                buf.delete_before_cursor(1)
                buf.insert_text("\n")
                return
            text = buf.text
            self._record_and_reset_input(text)
            self._handle_submit(text)

        @kb.add("up")
        def _(event):
            buf = self.input_buffer
            if buf.complete_state:
                buf.complete_previous()
            else:
                buf.auto_up(count=event.arg)

        @kb.add("down")
        def _(event):
            buf = self.input_buffer
            if buf.complete_state:
                buf.complete_next()
                return
            at_newest = buf.working_index >= len(buf._working_lines) - 1
            if not buf.text and at_newest and open_shell_viewer_action(self._handle_submit):
                return
            buf.auto_down(count=event.arg)

        @bind(kb, keys, "newline")
        def _(event):
            self.input_buffer.insert_text("\n")

        @bind(kb, keys, "paste_image")
        def _(event):
            paste_image_action(
                self.mode,
                self.input_buffer,
                self.invalidate,
                paste_fn=_kb.paste_image_into,
            )

        @kb.add("tab")
        def _(event):
            buf = self.input_buffer
            if buf.complete_state:
                buf.complete_next()
            else:
                buf.start_completion(select_first=False)

        @bind(kb, keys, "cycle_mode")
        def _(event):
            cycle_mode_action(self.mode, self.invalidate)

        @kb.add("pageup")
        def _(event):
            with self._lock:
                self._scroll_offset += max(1, (self._last_rows - 4) // 2)
            self.invalidate()

        @kb.add("pagedown")
        def _(event):
            with self._lock:
                self._scroll_offset = max(
                    0, self._scroll_offset - max(1, (self._last_rows - 4) // 2)
                )
            self.invalidate()

        @kb.add("c-c")
        def _(event):
            if self.input_buffer.text:
                self.input_buffer.reset()
                self.mode.notice = ""
                self.invalidate()
                return
            if self._busy:
                _interrupt_thread(self._worker)
                return
            now = time.monotonic()
            if now - getattr(self.mode, "_last_ctrl_c", 0.0) < 2.0:
                event.app.exit()
                return
            self.mode._last_ctrl_c = now
            self.mode.notice = "Press Ctrl+C again to exit"
            self.invalidate()

        @kb.add("c-d")
        def _(event):
            if self.input_buffer.text:
                self.input_buffer.delete()
            else:
                event.app.exit()

        @kb.add("escape", filter=~vim_enabled)
        def _(event):
            if self._sub_app is not None:
                return
            if self.input_buffer.complete_state:
                self.input_buffer.cancel_completion()
                return
            if self.input_buffer.text:
                self.input_buffer.reset()
                return
            if self._busy:
                _interrupt_thread(self._worker)
                return
            now = time.monotonic()
            if now - getattr(self.mode, "_last_esc", 0.0) < 0.8:
                self.mode._last_esc = 0.0
                trigger_rewind_action(self.mode, self._handle_submit, self.invalidate)
                return
            self.mode._last_esc = now

        @kb.add(
            "escape",
            filter=vim_enabled
            & Condition(
                lambda: self._busy and not self.input_buffer.text and self._sub_app is None
            ),
        )
        def _(event):
            _interrupt_thread(self._worker)

        @bind(kb, keys, "show_output")
        def _(event):
            show_output_action(self.mode, self.invalidate, busy=self._busy)

        @bind(kb, keys, "background")
        def _(event):
            background_shell_action(self.mode, busy=self._busy)

        @bind(kb, keys, "editor")
        def _(event):
            open_editor_action(
                self.input_buffer,
                editor_fn=_kb.open_in_editor,
            )

        @bind(kb, keys, "clear_screen")
        def _(event):
            clear_screen_action(self.clear_transcript)

        return kb

    # ----------------------------------------------------------- execution

    def _cancel_loop_timer(self) -> None:
        if self._loop_timer is not None:
            self._loop_timer.cancel()
            self._loop_timer = None
        cancel_mode = getattr(self.mode, "_cancel_loop_timer", None)
        if callable(cancel_mode):
            cancel_mode()

    def _schedule_loop_check(self, delay: float) -> None:
        if self._loop_timer is not None:
            self._loop_timer.cancel()
            self._loop_timer = None

        def due() -> None:
            app = self._app
            event_loop = getattr(app, "loop", None) if app is not None else None
            if app is not None and app.is_running and event_loop is not None:
                try:
                    event_loop.call_soon_threadsafe(self._on_loop_due)
                    return
                except Exception:
                    return
            if app is None:
                self._on_loop_due()

        timer = threading.Timer(max(0.0, delay), due)
        timer.daemon = True
        self._loop_timer = timer
        timer.start()

    def sync_loop_timer(self) -> None:
        """Arm or cancel the `/loop` timer for the running ResponsiveTUI."""
        if self._loop_timer is not None:
            self._loop_timer.cancel()
            self._loop_timer = None
        loop = getattr(self.mode, "loop", None)
        if loop is None:
            return
        self._schedule_loop_check(loop.next_at - time.time())

    def _on_loop_due(self) -> None:
        loop = getattr(self.mode, "loop", None)
        if loop is None:
            return
        if self._busy:
            return
        if self._sub_app is not None or self._in_terminal:
            self._schedule_loop_check(0.25)
            return
        if not loop.due():
            self.sync_loop_timer()
            return
        self._start_worker(self.mode._run_loop, ran_loop=True)

    def _on_app_start(self) -> None:
        self.consume_type_ahead()
        self.sync_loop_timer()

    def _start_worker(self, run_first: Callable[[], bool], *, ran_loop: bool = False) -> None:
        self._cancel_loop_timer()
        self._busy = True
        self._busy_started = time.monotonic()
        self.invalidate()

        def worker() -> None:
            should_continue = True
            loop_ran = ran_loop
            try:
                should_continue = run_first()
                while should_continue:
                    if self.mode.queued:
                        queued = self.mode.queued.pop(0)
                        self.append_user_message(queued)
                        should_continue = self.mode._handle_user_input(queued)
                    elif (
                        not loop_ran
                        and getattr(self.mode, "loop", None) is not None
                        and self.mode.loop.due()
                    ):
                        loop_ran = True
                        should_continue = self.mode._run_loop()
                    else:
                        break
            except KeyboardInterrupt:
                self.append_ansi("\nInterrupted.\n")
            except Exception as e:
                self.append_ansi(f"\nError: {e}\n")
            finally:
                self._busy = False
                self.consume_type_ahead()
                self.sync_editing_mode()
                if self._theme_name != current_theme().name:
                    self.sync_theme()
                if should_continue:
                    self.sync_loop_timer()
                self.invalidate()
                if not should_continue and self._app is not None and self._app.is_running:
                    self._app.exit()

        self._worker = threading.Thread(target=worker, name="joshu-tui-worker", daemon=True)
        self._worker.start()

    def _handle_submit(self, text: str) -> None:
        if not text or not text.strip():
            return
        if self._busy:
            self.mode._submit_while_running(text)
            self.invalidate()
            return
        self.append_user_message(text)
        self._start_worker(lambda: self.mode._handle_user_input(text))

    def invalidate(self) -> None:
        app = self._app
        if app is not None and app.is_running:
            try:
                app.invalidate()
            except Exception:
                pass

    # ------------------------------------------------------- run & preview

    def _make_console(self) -> Console:
        sink = _TUIConsoleSink(self.append_ansi)
        return _DynamicWidthConsole(
            self._live_size,
            file=sink,
            force_terminal=True,
            color_system=self._color_system,  # type: ignore[arg-type]
        )

    def run(self, **app_options: Any) -> None:
        """Run the full-screen responsive TUI until the user exits."""
        global _active_tui
        original_console = display.console
        original_show = self.mode._show_message
        tui_console = self._make_console()

        def show_message(message: str) -> None:
            self.append_ansi(str(message) + "\n")

        self._theme_name = current_theme().name
        self._app = Application(
            layout=self.layout,
            key_bindings=self.key_bindings,
            style=get_style(),
            full_screen=True,
            mouse_support=False,
            editing_mode=EditingMode.VI
            if getattr(self.mode, "vim_enabled", False)
            else EditingMode.EMACS,
            refresh_interval=0.25,
            **app_options,
        )
        _active_tui = self
        display.console = tui_console
        self.mode._show_message = show_message
        agent_ui = getattr(self.mode, "agent_ui", None)
        original_agent_console = None
        if agent_ui is not None and hasattr(agent_ui, "set_external_live"):
            original_agent_console = getattr(agent_ui, "console", None)
            agent_ui.console = tui_console
            agent_ui.set_external_live(self.invalidate)
        self.mode._start_background_work()
        try:
            self._app.run(pre_run=self._on_app_start)
        finally:
            self._cancel_loop_timer()
            _active_tui = None
            cur_ui = getattr(self.mode, "agent_ui", None)
            if cur_ui is not None and hasattr(cur_ui, "set_external_live"):
                cur_ui.set_external_live(None)
                if cur_ui is agent_ui and original_agent_console is not None:
                    cur_ui.console = original_agent_console
                elif getattr(cur_ui, "console", None) is tui_console:
                    cur_ui.console = original_console
            display.console = original_console
            self.mode._show_message = original_show
            self._app = None

    def render_screen(self, columns: int, rows: int) -> List[str]:
        """Render the exact prompt_toolkit layout into a `rows` x `columns` text grid.

        Used for deterministic layout & resize verification across terminal sizes.
        """
        self._last_cols, self._last_rows = columns, rows
        if self._app is None:
            # Avoid scheduling an asyncio background task for history loading when rendering offline
            self.input_buffer._load_history_task = _HISTORY_LOADED  # type: ignore[assignment]
            # Clear FormattedTextControl's per-render caches when rendering offline without app.run()
            for ctrl in self._dynamic_controls:
                ctrl._fragment_cache.clear()
                ctrl._content_cache.clear()
        screen = Screen(default_char=None, initial_width=columns)
        write_pos = WritePosition(xpos=0, ypos=0, width=columns, height=rows)
        mouse_handlers = _NoopMouseHandlers()
        self.layout.container.write_to_screen(
            screen,
            mouse_handlers,  # type: ignore[arg-type]
            write_pos,
            parent_style="",
            erase_bg=False,
            z_index=None,
        )
        grid: List[str] = []
        for y in range(rows):
            row_map = screen.data_buffer[y]
            line = "".join(row_map[x].char for x in range(columns))
            grid.append(line.rstrip())
        return grid


class _NoopMouseHandlers:
    def set_mouse_handler_for_range(
        self,
        x_min: int,
        x_max: int,
        y_min: int,
        y_max: int,
        handler: Callable[[MouseEvent], Any],
    ) -> None:
        pass
