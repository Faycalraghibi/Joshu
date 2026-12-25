"""Keyboard bindings for interactive mode.

Vim keys come from prompt_toolkit's own vi mode (`vim_mode: true` or /vim),
and Ctrl+R history search from its built-in bindings.
"""

import time
from typing import Optional

from .actions import (
    clear_screen_action,
    cycle_mode_action,
    has_background_shells,
    open_editor_action,
    open_in_editor,
    open_shell_viewer_action,
    paste_image_action,
    paste_image_into,
    show_output_action,
    trigger_rewind_action,
)

try:
    from prompt_toolkit.application import get_app, run_in_terminal
    from prompt_toolkit.enums import EditingMode
    from prompt_toolkit.filters import Condition
    from prompt_toolkit.key_binding import KeyBindings
    from prompt_toolkit.key_binding.vi_state import InputMode

    PROMPT_TOOLKIT_AVAILABLE = True
except ImportError:
    KeyBindings = None
    Condition = None
    get_app = None
    PROMPT_TOOLKIT_AVAILABLE = False


def vi_normal_mode() -> bool:
    """True while the prompt is in vi NORMAL (navigation) mode."""
    if not PROMPT_TOOLKIT_AVAILABLE:
        return False
    try:
        app = get_app()
    except Exception:
        return False
    return app.editing_mode == EditingMode.VI and app.vi_state.input_mode == InputMode.NAVIGATION


def configured_keys(interactive_mode):
    """The keys for each rebindable action (keybindings.json), noting problems once."""
    from .key_config import load_keybindings

    bindings, problems = load_keybindings()
    if problems:
        interactive_mode.notice = "keybindings.json: " + "; ".join(problems)
    return bindings


def bind(kb, bindings, action: str, **options):
    """Decorator: bind a handler to every key the action has (none when unbound)."""

    def register(handler):
        for keys in bindings.get(action, []):
            kb.add(*keys, **options)(handler)
        return handler

    return register


def create_key_bindings(interactive_mode) -> Optional[KeyBindings]:
    """Create key bindings for interactive mode."""
    if not PROMPT_TOOLKIT_AVAILABLE:
        return None

    kb = KeyBindings()
    keys = configured_keys(interactive_mode)
    vim_enabled = Condition(lambda: bool(getattr(interactive_mode, "vim_enabled", False)))

    @kb.add("c-c")
    def _(event):
        """Ctrl+C clears the input; on an empty prompt, twice in a row exits."""
        buffer = event.app.current_buffer
        if buffer.text:
            buffer.reset()
            interactive_mode.notice = ""
            return
        now = time.monotonic()
        if now - getattr(interactive_mode, "_last_ctrl_c", 0.0) < 2.0:
            event.app.exit(exception=KeyboardInterrupt)
            return
        interactive_mode._last_ctrl_c = now
        interactive_mode.notice = "Press Ctrl+C again to exit"
        event.app.invalidate()

    @kb.add("c-d")
    def _(event):
        """Ctrl+D on an empty prompt exits; otherwise deletes the next character."""
        buffer = event.app.current_buffer
        if buffer.text:
            buffer.delete()
        else:
            event.app.exit(exception=EOFError)

    @bind(kb, keys, "newline")
    def _(event):
        """Alt+Enter (or Shift+Enter set up with /terminal-setup) inserts a new line."""
        event.current_buffer.insert_text("\n")

    @kb.add(
        "enter",
        eager=True,
        filter=Condition(lambda: get_app().current_buffer.text.endswith("\\")),
    )
    def _(event):
        """A backslash at the end of the line continues on the next line."""
        buffer = event.current_buffer
        buffer.delete_before_cursor(1)
        buffer.insert_text("\n")

    @bind(kb, keys, "editor")
    def _(event):
        """Ctrl+G: write the prompt in your editor."""
        open_editor_action(event.current_buffer, editor_fn=open_in_editor)

    @bind(kb, keys, "paste_image")
    def _(event):
        """Alt+V: attach the image in the clipboard."""
        paste_image_action(
            interactive_mode,
            event.current_buffer,
            event.app.invalidate,
            paste_fn=paste_image_into,
        )

    @bind(kb, keys, "cycle_mode")
    def _(event):
        """Shift+Tab cycles default -> accept edits -> auto -> plan (see cycle_mode)."""
        cycle_mode_action(interactive_mode, event.app.invalidate)

    @bind(kb, keys, "show_output")
    def _(event):
        """Ctrl+O: the last request's tool output in full."""
        show_output_action(
            interactive_mode,
            event.app.invalidate,
            busy=False,
            in_terminal_runner=run_in_terminal,
        )

    def shells_to_view() -> bool:
        buffer = get_app().current_buffer
        if buffer.text or buffer.complete_state:
            return False
        return has_background_shells()

    @kb.add("down", filter=Condition(shells_to_view))
    def _(event):
        """Down on an empty prompt while background shells exist: the shells viewer."""
        open_shell_viewer_action(lambda cmd: event.app.exit(result=cmd))

    @bind(kb, keys, "clear_screen")
    def _(event):
        """Ctrl+L clears the screen, keeping what you typed."""
        clear_screen_action(event.app.renderer.clear)

    def rewind_or_clear(event, double: bool) -> None:
        buffer = event.app.current_buffer
        if buffer.complete_state:
            buffer.cancel_completion()
            return
        if buffer.text:
            buffer.reset()
            return
        now = time.monotonic()
        if double or now - getattr(interactive_mode, "_last_esc", 0.0) < 0.8:
            interactive_mode._last_esc = 0.0
            trigger_rewind_action(
                interactive_mode,
                lambda cmd: event.app.exit(result=cmd),
                event.app.invalidate,
            )
            return
        interactive_mode._last_esc = now

    @kb.add("escape", filter=~vim_enabled)
    def _(event):
        """Esc clears the input; twice on an empty prompt opens the rewind menu."""
        rewind_or_clear(event, double=False)

    @kb.add("escape", "escape", filter=~vim_enabled)
    def _(event):
        """Esc Esc (pressed quickly) on an empty prompt opens the rewind menu."""
        rewind_or_clear(event, double=True)

    return kb
