"""Shared keybinding action handlers used by both Simple REPL and ResponsiveTUI.

Keeping these actions in one place ensures keybindings.py (Simple REPL) and
tui.py (ResponsiveTUI) behave identically and never drift.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional


def open_in_editor(buffer: Any) -> None:
    """Edit the input in $VISUAL / $EDITOR (Notepad on Windows when neither is set)."""
    if os.name == "nt" and not (os.environ.get("VISUAL") or os.environ.get("EDITOR")):
        os.environ["EDITOR"] = "notepad"
    buffer.open_in_editor(validate_and_handle=False)


def open_editor_action(
    buffer: Any,
    *,
    in_terminal_runner: Optional[Callable[[Callable[[], Any]], Any]] = None,
    editor_fn: Optional[Callable[[Any], None]] = None,
) -> None:
    """Ctrl+G: edit the current prompt buffer in an external editor."""
    fn = open_in_editor if editor_fn is None else editor_fn
    if in_terminal_runner is not None:
        in_terminal_runner(lambda: fn(buffer))
    else:
        fn(buffer)


def paste_image_into(buffer: Any) -> str:
    """Attach the clipboard's image to the input (Alt+V); returns the notice to show."""
    from joshu.ui.clipboard import ClipboardError, grab_clipboard_image, image_reference

    try:
        path = grab_clipboard_image()
    except ClipboardError as e:
        return str(e)
    if path is None:
        return "No image in the clipboard"
    buffer.insert_text(image_reference(path))
    return ""


def paste_image_action(
    interactive_mode: Any,
    buffer: Any,
    invalidate: Callable[[], None],
    *,
    paste_fn: Optional[Callable[[Any], str]] = None,
) -> str:
    """Alt+V: paste a clipboard image reference into `buffer` and update the notice."""
    fn = paste_image_into if paste_fn is None else paste_fn
    notice = fn(buffer)
    interactive_mode.notice = notice
    invalidate()
    return notice


def cycle_mode_action(interactive_mode: Any, invalidate: Callable[[], None]) -> Any:
    """Shift+Tab: cycle default -> accept edits -> auto -> plan (and bypass if enabled)."""
    result = interactive_mode.cycle_mode()
    interactive_mode.notice = ""
    invalidate()
    return result


def show_output_action(
    interactive_mode: Any,
    invalidate: Callable[[], None],
    *,
    busy: bool = False,
    in_terminal_runner: Optional[Callable[[Callable[[], Any]], Any]] = None,
) -> None:
    """Ctrl+O: toggle verbose output while busy, or display expanded tool output when idle."""
    ui = getattr(interactive_mode, "agent_ui", None)
    if ui is None:
        interactive_mode.notice = "No tool output yet"
        invalidate()
        return
    if busy:
        ui.toggle_verbose()
    elif in_terminal_runner is not None:
        in_terminal_runner(ui.show_expanded)
    else:
        ui.show_expanded()


def has_background_shells() -> bool:
    """True when at least one background shell process is tracked."""
    try:
        from joshu.tools.shell_tool import list_background_processes

        return bool(list_background_processes())
    except Exception:
        return False


def open_shell_viewer_action(submit: Callable[[str], Any]) -> bool:
    """Down on an empty prompt when background shells exist: launch `/bashes`."""
    if not has_background_shells():
        return False
    submit("/bashes")
    return True


def background_shell_action(interactive_mode: Any, *, busy: bool = True) -> bool:
    """Ctrl+B while busy: move the active foreground shell command to the background."""
    if not busy:
        return False
    interactive_mode._move_to_background()
    return True


def clear_screen_action(clear_fn: Callable[[], None]) -> None:
    """Ctrl+L: clear the visible screen / transcript without discarding input."""
    clear_fn()


def trigger_rewind_action(
    interactive_mode: Any,
    submit: Callable[[str], Any],
    invalidate: Callable[[], None],
) -> bool:
    """Esc Esc on an empty prompt: open `/rewind` if there are prior requests."""
    agent = getattr(interactive_mode, "agent", None)
    if agent is not None and agent.requests():
        submit("/rewind")
        return True
    interactive_mode.notice = "Nothing to rewind"
    invalidate()
    return False
