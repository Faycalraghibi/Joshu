"""Live streaming renderables, working indicator, input box, and Markdown block splitting."""

from __future__ import annotations

import sys
import time
from typing import TYPE_CHECKING, Any, Callable, List, Optional, Tuple

from rich.segment import Segment
from rich.text import Text

from joshu.ui.theme import SPINNER_FRAMES, current_theme, style

if TYPE_CHECKING:
    from joshu.ui.agent_ui import ConsoleAgentUI

# Queued messages listed above the input box; the rest are counted
QUEUED_SHOWN = 3

__all__ = [
    "QUEUED_SHOWN",
    "queued_messages",
    "input_hint",
    "_one_line",
    "_running_shells",
    "_short",
    "input_box",
    "_Working",
    "_Trimmed",
    "_StreamView",
    "terminal_safe",
    "_elapsed",
    "_has_open_code_fence",
    "split_complete_blocks",
]

_DEFAULT_CURRENT_THEME = current_theme


def _resolve_theme() -> Any:
    """Look up current_theme(), honoring monkeypatches on joshu.ui.agent_ui."""
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        patched = getattr(agent_ui, "current_theme", None)
        if patched is not None and patched is not _DEFAULT_CURRENT_THEME:
            return patched()
    return current_theme()


def _s(role: str, *extra: str) -> str:
    """Rich style for a theme color role (accent, error, ...)."""
    return style(getattr(_resolve_theme(), role), *extra)


def _running_shells() -> int:
    try:
        from joshu.tools.shell_tool import running_background_count

        return running_background_count()
    except Exception:
        return 0


def queued_messages() -> List[str]:
    """Messages queued while the request runs (fallback when no callback is provided)."""
    return []


def input_hint() -> str:
    """The mode hint (plan, accept edits...) under the input box (fallback)."""
    return ""


_DEFAULT_QUEUED_MESSAGES = queued_messages
_DEFAULT_INPUT_HINT = input_hint


def _resolve_queued_messages() -> Callable[[], List[str]]:
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        patched = getattr(agent_ui, "queued_messages", None)
        if patched is not None and patched is not _DEFAULT_QUEUED_MESSAGES:
            return patched
    return queued_messages


def _resolve_input_hint() -> Callable[[], str]:
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        patched = getattr(agent_ui, "input_hint", None)
        if patched is not None and patched is not _DEFAULT_INPUT_HINT:
            return patched
    return input_hint


def _one_line(text: str, width: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= width else text[: max(1, width - 1)] + "…"


def _short(tokens: int) -> str:
    """1234 -> 1.2k, 12345 -> 12k."""
    if tokens < 1000:
        return str(tokens)
    if tokens < 10000:
        return f"{tokens / 1000:.1f}k"
    return f"{round(tokens / 1000)}k"


def input_box(
    width: int,
    typed: str,
    queued: List[str],
    cursor: Optional[int] = None,
    *,
    hint_text: Optional[str] = None,
) -> List[Text]:
    """
    The input box drawn under the working line while a request runs, so the
    place to type stays at the bottom like the prompt: what was typed so far,
    with the messages queued for when the request ends listed above it.
    """
    rule = Text("─" * max(10, width - 1), style=_s("rule"))
    rows = [Text()]
    for message in queued[:QUEUED_SHOWN]:
        rows.append(Text.assemble(("  ↳ ", "dim"), (_one_line(message, width - 6), "dim italic")))
    if len(queued) > QUEUED_SHOWN:
        rows.append(Text(f"    +{len(queued) - QUEUED_SHOWN} more queued", style="dim"))
    rows.append(rule)
    prompt = ("❯ ", _s("accent", "bold"))
    caret = ("▌", _s("accent"))
    if typed:
        at = len(typed) if cursor is None else max(0, min(cursor, len(typed)))
        rows.append(Text.assemble(prompt, (typed[:at], ""), caret, (typed[at:], "")))
    else:
        rows.append(Text.assemble(prompt, caret, ("Type to queue a message", "dim italic")))
    rows.append(rule)
    if typed.lstrip().startswith("/btw"):
        hint = "enter asks it now, without stopping the request"
    elif typed.strip():
        hint = "enter queues it for when this ends"
    else:
        hint = "enter queues a message · /btw <question> asks now"
    mode = _resolve_input_hint()() if hint_text is None else hint_text
    line = "  " + hint + (f"  ·  {mode}" if mode else "")
    rows.append(Text(line, style="dim", no_wrap=True, overflow="ellipsis"))
    return rows


class _Working:
    """Working indicator with elapsed time, re-rendered by rich.live."""

    def __init__(
        self,
        label: str = "Thinking",
        queued_messages_fn: Optional[Callable[[], List[str]]] = None,
        input_hint_fn: Optional[Callable[[], str]] = None,
    ) -> None:
        self.started = time.monotonic()
        self.label = label
        self.chars = 0  # streamed text so far, for the output-token estimate
        self._queued_messages_fn = queued_messages_fn
        self._input_hint_fn = input_hint_fn

    def _get_queued_messages(self) -> List[str]:
        fn = (
            self._queued_messages_fn
            if self._queued_messages_fn is not None
            else _resolve_queued_messages()
        )
        return list(fn())

    def _get_input_hint(self) -> str:
        fn = self._input_hint_fn if self._input_hint_fn is not None else _resolve_input_hint()
        return fn()

    def __rich_console__(self, console, options):
        elapsed = time.monotonic() - self.started
        frame = SPINNER_FRAMES[int(elapsed * 6) % len(SPINNER_FRAMES)]
        details = [_elapsed(elapsed)]
        if self.chars:
            details.append(f"↓ {_short(max(1, self.chars // 4))} tokens")
        shells = _running_shells()
        if shells:
            details.append(f"{shells} shell{'s' if shells != 1 else ''} running")
        queued = self._get_queued_messages()
        if queued:
            details.append(f"{len(queued)} queued")
        from joshu.tools.shell_tool import foreground_running, foreground_tail

        running = foreground_running()
        if running:
            details.append("ctrl+b to background")
        details.append("esc to interrupt")
        yield Text.assemble(
            (f"{frame} ", _s("accent", "bold")),
            (f"{self.label}… ", _s("accent")),
            (f"({' · '.join(details)})", "dim"),
        )
        if running:  # what the command prints, as it prints it
            for line in foreground_tail():
                yield Text(
                    "  │ " + _one_line(line, options.max_width - 4), style="dim", no_wrap=True
                )
        from joshu.ui.key_listener import listening, typing_cursor, typing_now

        if listening():  # interactive mode: keys typed now are read
            yield from input_box(
                options.max_width,
                typing_now(),
                queued,
                typing_cursor(),
                hint_text=self._get_input_hint(),
            )


class _Trimmed:
    """A renderable without blank lines at its edges.

    rich's Markdown starts a list or code block with an empty line, so a reply
    printed block by block would otherwise get uneven spacing.
    """

    def __init__(self, renderable: Any) -> None:
        self.renderable = renderable

    def __rich_console__(self, console, options):
        lines = console.render_lines(self.renderable, options, pad=False)

        def blank(line) -> bool:
            return not "".join(segment.text for segment in line).strip()

        while lines and blank(lines[0]):
            lines.pop(0)
        while lines and blank(lines[-1]):
            lines.pop()
        for line in lines:
            yield from line
            yield Segment.line()


class _StreamView:
    """The reply still being written, above the working indicator."""

    def __init__(self, ui: ConsoleAgentUI, working: _Working) -> None:
        self.ui = ui
        self.working = working
        self._cache_key: Optional[Tuple[int, str, bool, int]] = None
        self._cache_lines: List[List[Segment]] = []

    def __rich_console__(self, console, options):
        with self.ui._lock:
            thinking_text = self.ui._thinking
            pending = self.ui._pending
            version = self.ui._pending_version
            first = not self.ui._reply_started
        thinking = self.ui._thinking_tail(options.max_width, text=thinking_text)
        if thinking is not None:
            yield thinking
            yield Text()
        tail = pending.strip()
        if tail:
            key = (version, tail, first, options.max_width)
            if key != self._cache_key:
                if _has_open_code_fence(tail):
                    block = self.ui._plain_block(tail, first=first)
                else:
                    block = self.ui._message_block(tail, first=first)
                self._cache_lines = console.render_lines(block, options, pad=False)
                self._cache_key = key
            for line in self._cache_lines:
                yield from line
                yield Segment.line()
            yield Text()
        else:
            self._cache_key = None
            self._cache_lines = []
        yield self.working


def terminal_safe(text: str) -> str:
    """
    Text that lines up in the terminal. Emoji followed by the emoji variation
    selector (U+FE0F), like "➡️" or "⚠️", are drawn two cells wide by
    terminals but measured as one by rich, so padded lines overflow and wrap
    (and the live area redraws in the wrong place). Without the selector they
    are drawn in their one-cell text form.
    """
    return text.replace("\ufe0f", "")


def _elapsed(seconds: float) -> str:
    seconds = int(seconds)
    return f"{seconds // 60}m {seconds % 60}s" if seconds >= 60 else f"{seconds}s"


def _has_open_code_fence(text: str) -> bool:
    """True when `text` contains an unclosed ``` or ~~~ code fence."""
    fence: Optional[str] = None
    for line in text.split("\n"):
        stripped = line.strip()
        marker = stripped[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif marker == fence and stripped.strip("`~") == "":
                fence = None
    return fence is not None


def split_complete_blocks(text: str) -> tuple[str, str]:
    """Split streamed Markdown into finished blocks and the block still being written.

    A block is finished at a blank line outside a code fence, so a printed
    block never changes once later text arrives.
    """
    fence: Optional[str] = None
    cut = 0
    position = 0
    lines = text.split("\n")
    for index, line in enumerate(lines):
        position += len(line) + 1
        if index == len(lines) - 1:
            break  # the last line may still be growing
        stripped = line.strip()
        marker = stripped[:3]
        if marker in ("```", "~~~"):
            if fence is None:
                fence = marker
            elif marker == fence and stripped.strip("`~") == "":
                fence = None
            continue
        if fence is None and not stripped:
            cut = position
    return text[:cut], text[cut:]
