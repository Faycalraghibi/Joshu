"""Shared JSON-decision completion and non-greedy JSON object extraction."""

from __future__ import annotations

import json
from typing import Any, Callable, Dict, List, Optional


def extract_json_object(
    text: str,
    *,
    predicate: Optional[Callable[[Dict[str, Any]], bool]] = None,
) -> Optional[Dict[str, Any]]:
    """
    Extract the first valid JSON object (`dict`) from `text` using `raw_decode`.

    Scans `{` positions sequentially so surrounding prose containing braces
    (e.g. `Checking {path}: {"ok": true}` or `{"ok": true} (see {note})`)
    does not break parsing. When `predicate` is given, keeps scanning after
    non-matching objects until one satisfies it.
    """
    if not text:
        return None
    decoder = json.JSONDecoder()
    pos = text.find("{")
    while pos != -1:
        try:
            obj, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            pos = text.find("{", pos + 1)
            continue
        if isinstance(obj, dict) and (predicate is None or predicate(obj)):
            return obj
        pos = text.find("{", end)
    return None


def complete_json_decision(
    client: Any,
    messages: List[Dict[str, Any]],
    *,
    max_tokens: int,
    timeout: Optional[float] = None,
    on_usage: Optional[Callable[[Dict[str, int]], None]] = None,
) -> str:
    """
    Run a deterministic, non-thinking completion for a JSON decision prompt.

    Falls back to basic `(max_tokens, temperature=0.0)` when a custom or test
    client does not accept the `thinking` or `timeout` keyword arguments.
    """
    options: Dict[str, Any] = {
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "thinking": False,
    }
    if timeout is not None:
        options["timeout"] = timeout
    try:
        turn = client.complete(messages, **options)
    except TypeError:  # a client without thinking/timeout kwargs
        turn = client.complete(messages, max_tokens=max_tokens, temperature=0.0)
    if on_usage is not None and getattr(turn, "usage", None):
        on_usage(turn.usage)
    return str(getattr(turn, "content", "") or "")
