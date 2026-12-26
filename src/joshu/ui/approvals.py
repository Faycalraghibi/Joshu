"""Approval prompts and interactive ask_user menu helpers."""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict, List, Optional, TypeVar

from joshu.core.permissions import ApprovalChoice

_T = TypeVar("_T")

OTHER = "\x00other"  # the "type your own answer" option

__all__ = [
    "OTHER",
    "_always_scope",
    "_choose",
    "_ask_one",
    "_option_label",
    "_ask_typed",
    "_ask_feedback",
]


def _always_scope(tool: str, label: str, arguments: Dict[str, Any]) -> str:
    """What "don't ask again" covers (see PermissionManager._remember), or "" if nothing."""
    from joshu.core.permissions import command_key

    if tool == "run_shell_command":
        key = command_key(str(arguments.get("command", "")))
        return f"`{key}` commands" if key else ""
    if tool in ("replace", "multi_edit", "notebook_edit", "apply_patch"):
        return f"{label} edits" if tool == "notebook_edit" else "file edits"
    if tool == "write_file":
        return "creating files"
    return label


def _resolve_menu_helpers() -> tuple[Any, Any, Any, Optional[Any]]:
    """Resolve menu callables, honoring monkeypatches on joshu.ui.menu and joshu.ui.agent_ui."""
    from joshu.ui import menu as menu_mod

    menu_fn = menu_mod.menu
    multi_menu_fn = menu_mod.multi_menu
    can_show_override: Optional[Any] = None

    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        if hasattr(agent_ui, "can_show_menu"):
            can_show_override = getattr(agent_ui, "can_show_menu")
        if hasattr(agent_ui, "menu"):
            menu_fn = getattr(agent_ui, "menu")
        if hasattr(agent_ui, "multi_menu"):
            multi_menu_fn = getattr(agent_ui, "multi_menu")

    return menu_mod.MenuUnavailable, menu_fn, multi_menu_fn, can_show_override


def _run_in_terminal(fn: Callable[[], _T]) -> _T:
    """Run blocking terminal I/O inside ResponsiveTUI.run_in_terminal when active."""
    try:
        from joshu.ui.interactive.tui import run_in_terminal_if_tui
    except Exception:
        return fn()
    return run_in_terminal_if_tui(fn)


def _choose(question: str, options: List[tuple]) -> ApprovalChoice:
    """Arrow-key menu (prompt_toolkit), or a typed number without a terminal."""
    try:
        MenuUnavailable, menu_fn, _multi_menu_fn, can_show_override = _resolve_menu_helpers()
        if can_show_override is not None and not can_show_override():
            raise MenuUnavailable("menu disabled")
        return menu_fn(question, options, cancel=ApprovalChoice.NO)
    except (EOFError, KeyboardInterrupt):
        return ApprovalChoice.NO
    except (ImportError, MenuUnavailable):
        pass

    def _prompt_choice() -> ApprovalChoice:
        print(question)
        for number, (_value, label) in enumerate(options, start=1):
            print(f"  {number}. {label}")
        while True:
            try:
                answer = input("> ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return ApprovalChoice.NO
            if answer in ("", "1", "y", "yes"):
                return options[0][0]
            if answer.isdigit() and 1 <= int(answer) <= len(options):
                return options[int(answer) - 1][0]
            if answer in ("n", "no"):
                return ApprovalChoice.NO
            if answer in ("a", "always") and len(options) == 3:
                return options[1][0]

    return _run_in_terminal(_prompt_choice)


def _resolve_ask_typed() -> Any:
    """Resolve _ask_typed, honoring monkeypatches on joshu.ui.agent_ui."""
    agent_ui = sys.modules.get("joshu.ui.agent_ui")
    if agent_ui is not None:
        patched = getattr(agent_ui, "_ask_typed", None)
        if patched is not None and patched is not _ask_typed:
            return patched
    return _ask_typed


def _ask_one(question: Any) -> Any:
    """One question: chosen labels, typed text, or None when skipped (Esc)."""
    options = [
        (label, _option_label(label, description)) for label, description in question.options
    ]
    options.append((OTHER, _option_label("Other", "type your own answer")))
    ask_typed_fn = _resolve_ask_typed()
    try:
        MenuUnavailable, menu_fn, multi_menu_fn, can_show_override = _resolve_menu_helpers()
        try:
            if can_show_override is not None and not can_show_override():
                raise MenuUnavailable("menu disabled")
            from joshu.ui.interactive.tui import active_tui

            prompt_text = question.question if active_tui() is not None else ""
            if question.multi_select:
                chosen = multi_menu_fn(prompt_text, options, cancel=None)
            else:
                picked = menu_fn(prompt_text, options, cancel=None)
                chosen = None if picked is None else [picked]
        except MenuUnavailable:
            chosen = ask_typed_fn(question, options)
    except ImportError:
        chosen = ask_typed_fn(question, options)
    if chosen is None:
        return None
    if OTHER in chosen:

        def _read_other() -> str:
            try:
                return input("  Your answer: ").strip()
            except EOFError:
                return ""

        typed = _run_in_terminal(_read_other)
        rest = [c for c in chosen if c != OTHER]
        if typed:
            return typed if not rest else ", ".join(rest + [typed])
        chosen = rest
    return chosen or None


def _option_label(label: str, description: str) -> Any:
    """Menu text: the label, then its description dimmed."""
    if not description:
        return label
    try:
        from prompt_toolkit.formatted_text import FormattedText

        return FormattedText([("", label), ("fg:ansibrightblack", f"  {description}")])
    except ImportError:
        return f"{label}  {description}"


def _ask_typed(question: Any, options: List[tuple]) -> Optional[List[str]]:
    """Without a terminal menu: numbered options, answered by number(s)."""

    def _prompt_typed() -> Optional[List[str]]:
        for number, (_value, label) in enumerate(options, start=1):
            text = label if isinstance(label, str) else "".join(part[1] for part in label)
            print(f"  {number}. {text}")
        hint = "numbers separated by commas" if question.multi_select else "a number"
        while True:
            try:
                raw = input(f"  Choose ({hint}, Enter to skip): ").strip()
            except EOFError:
                return None
            if not raw:
                return None
            picks = [p.strip() for p in raw.split(",") if p.strip()]
            if all(p.isdigit() and 1 <= int(p) <= len(options) for p in picks) and (
                question.multi_select or len(picks) == 1
            ):
                return [options[int(p) - 1][0] for p in picks]
            print(f"  Please enter {hint} from the list.")

    return _run_in_terminal(_prompt_typed)


def _ask_feedback() -> Optional[str]:
    """Optional note for the model after declining (Enter to skip)."""

    def _prompt_feedback() -> Optional[str]:
        try:
            note = input("  Tell Joshu what to do differently (Enter to skip): ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        return note or None

    return _run_in_terminal(_prompt_feedback)
