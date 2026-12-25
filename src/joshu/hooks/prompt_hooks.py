"""
Prompt hooks: a model decides instead of a script.

A hook entry with `prompt` (or a Claude Code hook of type "prompt") sends the
prompt and the event (as JSON, in place of `$ARGUMENTS`, or after the prompt)
to a model, which answers {"ok": true} or {"ok": false, "reason": "..."}.
`ok: false` blocks the event like a script exiting with code 2; for `stop`,
it sends the agent back to work with the reason. The model is `hook_model`,
or the configured one. If it can't be reached or answers something else, the
event goes ahead by default (and the problem is logged), or blocks when
`on_failure: "block"` is set, as with a failing script or HTTP hook.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any, Optional

from joshu.hooks.schemas import HookResponse, HookResult

logger = logging.getLogger(__name__)

SYSTEM = (
    "You are a hook in a coding agent: you decide whether an event may go ahead. "
    "Follow the instructions, judge the event (JSON), and reply with JSON only: "
    '{"ok": true} to let it go ahead, or {"ok": false, "reason": "..."} to stop it, '
    "with a short reason the agent can act on."
)
_client: Any = None
_client_key: Optional[tuple[Optional[str], Optional[str], Optional[str]]] = None
_client_lock = threading.Lock()
DEFAULT_PROMPT_HOOK_TIMEOUT = 10.0


def _current_client_key() -> tuple[Optional[str], Optional[str], Optional[str]]:
    from joshu.core.config import get_config_manager

    config = get_config_manager()
    hook_model = str(config.get("hook_model", "") or "") or None
    provider = str(config.get("provider", "") or "") or None
    model = str(config.get("model", "") or "") or None
    return (hook_model, provider, model)


def _hook_client() -> Any:
    global _client, _client_key
    key = _current_client_key()
    with _client_lock:
        if _client is None or _client_key != key:
            from joshu.core.llm_client import create_chat_client

            _client = create_chat_client(key[0], timeout=DEFAULT_PROMPT_HOOK_TIMEOUT, max_retries=1)
            _client_key = key
        return _client


def reset() -> None:
    """Forget the client (tests, or after the model setting changes)."""
    global _client, _client_key
    with _client_lock:
        _client = None
        _client_key = None


def decision(text: str) -> Optional[dict[str, Any]]:
    """The {"ok": ...} object in a model's reply, or None."""
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return None
    return data if isinstance(data, dict) and isinstance(data.get("ok"), bool) else None


def _prompt_failure(what: str, on_failure: str) -> HookResult:
    if on_failure == "block":
        return HookResult(
            success=False,
            allowed=False,
            response=HookResponse(action="block", message=f"the hook `prompt` failed ({what})"),
            error=what,
        )
    return HookResult(success=False, allowed=True, error=what)


def run_prompt_hook(
    prompt: str,
    event_json: str,
    timeout: Optional[int] = None,
    *,
    on_failure: str = "allow",
) -> HookResult:
    instructions = (
        prompt.replace("$ARGUMENTS", event_json)
        if "$ARGUMENTS" in prompt
        else f"{prompt}\n\nEvent:\n{event_json}"
    )
    messages = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": instructions}]
    options: dict[str, Any] = {"max_tokens": 400, "temperature": 0.0, "thinking": False}
    if timeout is not None:
        options["timeout"] = timeout
    try:
        client = _hook_client()
        try:
            turn = client.complete(messages, **options)
        except TypeError:  # a client without thinking/timeout kwargs
            turn = client.complete(messages, max_tokens=400, temperature=0.0)
    except Exception as e:
        logger.warning(f"Prompt hook couldn't ask the model: {e}")
        return _prompt_failure(str(e) or type(e).__name__, on_failure)
    answer = decision(turn.content or "")
    if answer is None:
        logger.warning(f"Prompt hook got no decision: {(turn.content or '')[:120]!r}")
        return _prompt_failure("no decision in the reply", on_failure)
    if answer.get("ok") is False:
        reason = str(answer.get("reason") or "A prompt hook stopped this.")
        return HookResult(
            success=True, allowed=False, response=HookResponse(action="block", message=reason)
        )
    return HookResult(success=True, allowed=True)
