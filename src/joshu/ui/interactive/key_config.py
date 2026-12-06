"""
Rebindable keys: ~/.joshu/keybindings.json maps an action to its keys.

    {
      "editor": "ctrl+x ctrl+e",       # a chord: ctrl+x, then ctrl+e
      "paste_image": ["alt+v", "f6"],  # several keys
      "clear_screen": null             # no key
    }

Keys are written ctrl+x, alt+x, shift+tab, f1..f24, pageup, home, ...; a space
separates the keys of a chord. Prompt_toolkit's own names (c-x, escape, s-tab)
work too. Enter, Ctrl+C, Ctrl+D, Esc and the arrow keys keep their meaning.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

Keys = Tuple[str, ...]

# action -> (default keys, what it does)
ACTIONS: Dict[str, Tuple[List[str], str]] = {
    "newline": (["alt+enter"], "Insert a new line"),
    "editor": (["ctrl+g"], "Write the prompt in your editor"),
    "paste_image": (["alt+v"], "Attach the image in the clipboard"),
    "cycle_mode": (["shift+tab"], "Cycle permission modes"),
    "show_output": (["ctrl+o"], "Show tool output in full"),
    "clear_screen": (["ctrl+l"], "Clear the screen"),
    "background": (["ctrl+b"], "Move the running shell command to the background (full screen)"),
}

_NAMES = {"esc": "escape", "return": "enter", "del": "delete", "ins": "insert", "space": " "}
# prompt_toolkit's names for keys that are control characters
_LABELS = {
    "c-m": "Enter",
    "c-i": "Tab",
    "c-h": "Backspace",
    "s-tab": "Shift+Tab",
    "pageup": "PageUp",
    "pagedown": "PageDown",
    " ": "Space",
}


def keybindings_path() -> Path:
    return Path.home() / ".joshu" / "keybindings.json"


def parse_keys(text: str) -> Keys:
    """'ctrl+x ctrl+e' -> ('c-x', 'c-e'); 'alt+v' -> ('escape', 'v'). Raises ValueError."""
    from prompt_toolkit.key_binding.key_bindings import _parse_key

    keys: List[str] = []
    for part in text.strip().split():
        lowered = part.lower()
        alt = False
        modifiers = lowered.split("+")
        base = modifiers.pop()
        if not base:
            raise ValueError(f"no key in '{part}'")
        prefix = ""
        for modifier in modifiers:
            if modifier in ("alt", "meta", "option"):
                alt = True
            elif modifier in ("ctrl", "control", "c"):
                prefix += "c-"
            elif modifier == "shift":
                prefix += "s-"
            else:
                raise ValueError(f"unknown modifier '{modifier}' in '{part}'")
        base = _NAMES.get(base, base)
        key = prefix + base if prefix else base
        if alt:
            keys.append("escape")
        keys.append(_parse_key(key))
    if not keys:
        raise ValueError("empty key")
    return tuple(keys)


def load_keybindings(
    path: Optional[Path] = None,
) -> Tuple[Dict[str, List[Keys]], List[str]]:
    """Every action's keys (the file's, else the defaults), and problems with the file."""
    bindings = {action: [parse_keys(k) for k in keys] for action, (keys, _) in ACTIONS.items()}
    problems: List[str] = []
    path = path or keybindings_path()
    if not path.is_file():
        return bindings, problems
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return bindings, [f"{path}: {e}"]
    if not isinstance(data, dict):
        return bindings, [f"{path}: expected an object of action: keys"]
    for action, value in data.items():
        if action not in ACTIONS:
            problems.append(f"{path}: unknown action '{action}' (known: {', '.join(ACTIONS)})")
            continue
        if value is None or value == "" or value == []:
            bindings[action] = []
            continue
        texts = [value] if isinstance(value, str) else value
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            problems.append(f"{path}: {action} must be a key, a list of keys, or null")
            continue
        try:
            bindings[action] = [parse_keys(t) for t in texts]
        except ValueError as e:
            problems.append(f"{path}: {action}: {e}")
    return bindings, problems


def describe(keys: Keys) -> str:
    """('escape', 'v') -> 'Alt+V', ('c-x', 'c-e') -> 'Ctrl+X Ctrl+E'."""
    parts: List[str] = []
    alt = False
    for key in keys:
        name = key.value if hasattr(key, "value") else str(key)
        if name == "escape" and not alt and key is not keys[-1]:
            alt = True
            continue
        label = name
        if name in _LABELS:
            label = _LABELS[name]
        elif name.startswith("c-"):
            label = "Ctrl+" + name[2:].upper()
        elif name.startswith("s-"):
            label = "Shift+" + name[2:].capitalize()
        elif len(name) == 1:
            label = name.upper()
        else:
            label = name.capitalize()
        parts.append(("Alt+" if alt else "") + label)
        alt = False
    return " ".join(parts)
