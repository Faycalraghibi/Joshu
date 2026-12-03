"""
Hook Dispatcher.

Executes hook scripts and manages hook registration.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from joshu.hooks.events import HookEvent, HookExitCode
from joshu.hooks.schemas import HookPayload, HookResponse, HookResult

logger = logging.getLogger(__name__)

DEFAULT_HOOK_TIMEOUT = 10

# Events whose hooks may add context to the conversation with plain stdout
CONTEXT_EVENTS = {HookEvent.BEFORE_AGENT, HookEvent.SESSION_START}


@dataclass
class HookConfig:
    """Configuration for the hook system."""

    enabled: bool = True
    timeout: int = DEFAULT_HOOK_TIMEOUT
    hooks_dir: Optional[Path] = None

    hooks: Dict[HookEvent, List[Path]] = field(default_factory=dict)


@dataclass
class RegisteredHook:
    """A registered hook script."""

    event: HookEvent
    script_path: Path
    enabled: bool = True
    priority: int = 0  # Lower = runs first
    command: Optional[str] = None  # shell command; used instead of script_path when set
    timeout: Optional[int] = None  # seconds; falls back to the dispatcher timeout
    # Claude Code style: a regex over the tool name (or session_start's source)
    matcher: Optional[str] = None
    # A "prompt" hook: a model decides, from this prompt and the event
    prompt: Optional[str] = None
    # "block": a hook that crashes, times out or exits with a code other than
    # 0 or 2 blocks the action (default "allow": it's ignored)
    on_failure: str = "allow"
    # An "http" hook: the payload is POSTed here; the response body is read
    # like a command hook's stdout (headers: ${VAR} expanded)
    url: Optional[str] = None
    headers: Dict[str, str] = field(default_factory=dict)
    # Fires only for this session (a sub-agent's own hooks); None: for all
    session_id: Optional[str] = None


class HookDispatcher:
    """
    Dispatches events to registered hook scripts.

    Hook scripts communicate via:
    - stdin: JSON payload with event data
    - stdout: JSON response with modifications
    - exit code: 0=allow, 2=block, other=warn
    """

    _instance: Optional["HookDispatcher"] = None

    def __new__(cls) -> "HookDispatcher":
        """Ensure singleton instance."""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._hooks = {}
            cls._instance._config = HookConfig()
            cls._instance._python_hooks = {}
        return cls._instance

    def __init__(self):
        """Initialize the dispatcher."""
        if not hasattr(self, "_initialized"):
            self._hooks: Dict[HookEvent, List[RegisteredHook]] = {}
            self._config = HookConfig()
            self._python_hooks: Dict[HookEvent, List[Callable]] = {}
            self._initialized = True

    @property
    def config(self) -> HookConfig:
        """Get hook configuration."""
        return self._config

    def configure(self, config: HookConfig) -> None:
        """Set hook configuration."""
        self._config = config

        for event, paths in config.hooks.items():
            for path in paths:
                self.register_hook(event, path)

    def register_hook(
        self,
        event: HookEvent,
        script_path: Path,
        priority: int = 0,
    ) -> bool:
        """
        Register a hook script for an event.

        Args:
            event: Event to hook
            script_path: Path to hook script
            priority: Execution priority (lower = first)

        Returns:
            True if registration successful
        """
        if not script_path.exists():
            logger.warning(f"Hook script not found: {script_path}")
            return False

        if event not in self._hooks:
            self._hooks[event] = []

        hook = RegisteredHook(
            event=event,
            script_path=script_path,
            priority=priority,
        )
        self._hooks[event].append(hook)

        self._hooks[event].sort(key=lambda h: h.priority)

        logger.info(f"Registered hook for {event.value}: {script_path}")
        return True

    def register_command_hook(
        self,
        event: HookEvent,
        command: str,
        timeout: Optional[int] = None,
        matcher: Optional[str] = None,
        on_failure: str = "allow",
    ) -> None:
        """Register a shell command as a hook (payload JSON on stdin)."""
        hook = RegisteredHook(
            event=event,
            script_path=Path(command),
            command=command,
            timeout=timeout,
            matcher=matcher,
            on_failure=on_failure,
        )
        self._hooks.setdefault(event, []).append(hook)
        logger.info(f"Registered hook for {event.value}: {command}")

    def register_http_hook(
        self,
        event: HookEvent,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[int] = None,
        matcher: Optional[str] = None,
        on_failure: str = "allow",
    ) -> None:
        """Register a URL the payload is POSTed to as a hook."""
        hook = RegisteredHook(
            event=event,
            script_path=Path(url),
            url=url,
            headers=dict(headers or {}),
            timeout=timeout,
            matcher=matcher,
            on_failure=on_failure,
        )
        self._hooks.setdefault(event, []).append(hook)
        logger.info(f"Registered HTTP hook for {event.value}: {url}")

    def register_prompt_hook(
        self,
        event: HookEvent,
        prompt: str,
        timeout: Optional[int] = None,
        matcher: Optional[str] = None,
    ) -> None:
        """Register a hook a model decides (see joshu.hooks.prompt_hooks)."""
        hook = RegisteredHook(
            event=event,
            script_path=Path("prompt"),
            timeout=timeout,
            matcher=matcher,
            prompt=prompt,
        )
        self._hooks.setdefault(event, []).append(hook)
        logger.info(f"Registered prompt hook for {event.value}")

    def clear_script_hooks(self) -> None:
        """Remove the configured script and command hooks (Python and sub-agent hooks stay)."""
        for event in list(self._hooks):
            self._hooks[event] = [h for h in self._hooks[event] if h.session_id is not None]

    def set_session_hooks(self, session_id: str, settings: Dict[str, Any]) -> List[str]:
        """
        Register a `hooks:` mapping that fires only for `session_id` (replacing
        that session's earlier ones). Returns the problems found.
        """
        for event in list(self._hooks):
            self._hooks[event] = [h for h in self._hooks[event] if h.session_id != session_id]
        before = {event: list(hooks) for event, hooks in self._hooks.items()}
        problems = _register_hooks(self, settings or {}, f"{session_id} hooks")
        for event, hooks in self._hooks.items():
            for hook in hooks:
                if hook not in before.get(event, []):
                    hook.session_id = session_id
        return problems

    def register_python_hook(
        self,
        event: HookEvent,
        handler: Callable[[HookPayload], HookResponse],
    ) -> None:
        """
        Register a Python function as a hook.

        Args:
            event: Event to hook
            handler: Handler function
        """
        if event not in self._python_hooks:
            self._python_hooks[event] = []
        self._python_hooks[event].append(handler)
        logger.info(f"Registered Python hook for {event.value}")

    def unregister_hook(self, event: HookEvent, script_path: Path) -> bool:
        """
        Unregister a hook script.

        Args:
            event: Event type
            script_path: Path to hook script

        Returns:
            True if unregistered successfully
        """
        if event not in self._hooks:
            return False

        original_len = len(self._hooks[event])
        self._hooks[event] = [h for h in self._hooks[event] if h.script_path != script_path]

        return len(self._hooks[event]) < original_len

    def dispatch(
        self,
        event: HookEvent,
        payload: HookPayload,
    ) -> HookResult:
        """
        Dispatch an event to all registered hooks.

        Args:
            event: Event to dispatch
            payload: Event payload

        Returns:
            Combined result from all hooks
        """
        if not self._config.enabled:
            return HookResult(success=True, allowed=True)

        script_hooks = self._hooks.get(event, [])
        python_hooks = self._python_hooks.get(event, [])

        if not script_hooks and not python_hooks:
            return HookResult(success=True, allowed=True)

        contexts: List[str] = []
        # before_tool decisions: "ask" from any hook wins over "allow"
        permission: Optional[str] = None
        reasons: List[str] = []

        def decide(response: Optional[HookResponse]) -> None:
            nonlocal permission
            if response is None:
                return
            if response.updated_input is not None:
                payload.data["arguments"] = response.updated_input
            if response.permission == "ask" or (
                response.permission == "allow" and permission is None
            ):
                permission = response.permission
                if response.message:
                    reasons.append(response.message)

        for handler in python_hooks:
            try:
                response = handler(payload)
                if response.additional_context:
                    contexts.append(response.additional_context)
                if response.action == "block":
                    return HookResult(
                        success=True,
                        allowed=False,
                        response=response,
                    )
                if response.action == "modify" and response.modified_data:
                    payload.data.update(response.modified_data)
                decide(response)
            except Exception as e:
                logger.error(f"Python hook error: {e}")

        from joshu.core.claude_compat import matches

        for hook in script_hooks:
            if not hook.enabled or not matches(hook.matcher, payload.event.value, payload.data):
                continue
            if hook.session_id is not None and hook.session_id != payload.session_id:
                continue

            result = self._execute_hook(hook, payload)

            if result.should_block:
                return result

            if result.modified_data:
                payload.data.update(result.modified_data)
            if result.context:
                contexts.append(result.context)
            decide(result.response)

        return HookResult(
            success=True,
            allowed=True,
            response=HookResponse(
                action="allow",
                modified_data=payload.data if payload.data else None,
                additional_context="\n\n".join(contexts) or None,
                permission=permission,
                message="; ".join(reasons) or None,
            ),
        )

    def _execute_hook(
        self,
        hook: RegisteredHook,
        payload: HookPayload,
    ) -> HookResult:
        """
        Execute a single hook script.

        Args:
            hook: Hook to execute
            payload: Event payload

        Returns:
            Hook result
        """
        try:
            from joshu.core.claude_compat import hook_input

            # Joshu's fields, plus those of Claude Code hooks (hook_event_name,
            # tool_name, tool_input, cwd, ...), so scripts written for it work
            payload_json = json.dumps(
                {
                    **hook_input(payload.event.value, payload.session_id, payload.data),
                    **payload.to_dict(),
                },
                default=str,
            )
            if hook.prompt is not None:
                from joshu.hooks.prompt_hooks import run_prompt_hook

                return run_prompt_hook(hook.prompt, payload_json, hook.timeout)
            if hook.url is not None:
                return self._execute_http(hook, payload, payload_json)

            if hook.command:
                argv: Any = hook.command
            elif hook.script_path.suffix == ".py":
                # .py files aren't directly executable on Windows
                argv = [sys.executable, str(hook.script_path)]
            else:
                argv = [str(hook.script_path)]

            result = subprocess.run(
                argv,
                shell=bool(hook.command),
                input=payload_json,
                capture_output=True,
                text=True,
                timeout=hook.timeout or self._config.timeout,
            )

            exit_code = result.returncode

            response = None
            if result.stdout.strip():
                try:
                    response_data = json.loads(result.stdout)
                    if not isinstance(response_data, dict):
                        raise json.JSONDecodeError("not an object", result.stdout, 0)
                    response = HookResponse.from_dict(response_data)
                except json.JSONDecodeError:
                    if payload.event in CONTEXT_EVENTS:
                        # Plain text from these hooks is context for the model
                        response = HookResponse(additional_context=result.stdout.strip()[:10000])
                    else:
                        logger.warning(f"Invalid JSON from hook: {result.stdout[:100]}")

            allowed = exit_code != HookExitCode.BLOCK
            if not allowed and (response is None or not response.message):
                # Exit code 2 without a JSON reason: stderr explains the block
                reason = result.stderr.strip()[:500] or None
                response = HookResponse(action="block", message=reason)

            if exit_code not in (HookExitCode.ALLOW, HookExitCode.BLOCK):
                logger.warning(f"Hook {hook.script_path} exited with code {exit_code}")
                if result.stderr:
                    logger.warning(f"Hook stderr: {result.stderr[:200]}")
                if hook.on_failure == "block":
                    detail = result.stderr.strip()[:500]
                    return self._failed(
                        hook, f"exit code {exit_code}" + (f": {detail}" if detail else "")
                    )

            return HookResult(
                success=True,
                allowed=allowed,
                response=response,
                exit_code=exit_code,
            )

        except subprocess.TimeoutExpired:
            logger.error(f"Hook timed out: {hook.script_path}")
            if hook.on_failure == "block":
                return self._failed(hook, "timed out")
            return HookResult(
                success=False,
                allowed=True,  # Allow on timeout (fail-open)
                error="Hook execution timed out",
            )
        except Exception as e:
            logger.error(f"Hook execution error: {e}")
            if hook.on_failure == "block":
                return self._failed(hook, str(e))
            return HookResult(
                success=False,
                allowed=True,  # Allow on error (fail-open)
                error=str(e),
            )

    def _execute_http(self, hook: RegisteredHook, payload: HookPayload, body: str) -> HookResult:
        """POST the payload to an http hook; a 2xx JSON body is its answer."""
        import httpx

        from joshu.mcp.transports.http import expand_variables

        headers = {k: expand_variables(str(v)) for k, v in hook.headers.items()}
        headers.setdefault("Content-Type", "application/json")
        try:
            reply = httpx.post(
                str(hook.url),
                content=body.encode("utf-8"),
                headers=headers,
                timeout=hook.timeout or self._config.timeout,
            )
        except httpx.HTTPError as e:
            logger.error(f"HTTP hook {hook.url} failed: {e}")
            if hook.on_failure == "block":
                return self._failed(hook, str(e) or type(e).__name__)
            return HookResult(success=False, allowed=True, error=str(e))
        if not reply.is_success:
            logger.warning(f"HTTP hook {hook.url} answered {reply.status_code}")
            if hook.on_failure == "block":
                return self._failed(hook, f"HTTP {reply.status_code}")
            return HookResult(success=False, allowed=True, error=f"HTTP {reply.status_code}")
        response = None
        text = reply.text.strip()
        if text:
            try:
                data = json.loads(text)
                if isinstance(data, dict):
                    response = HookResponse.from_dict(data)
            except json.JSONDecodeError:
                if payload.event in CONTEXT_EVENTS:
                    response = HookResponse(additional_context=text[:10000])
        return HookResult(success=True, allowed=True, response=response)

    @staticmethod
    def _failed(hook: RegisteredHook, what: str) -> HookResult:
        """A failed hook with on_failure: block."""
        name = hook.command or hook.url or str(hook.script_path)
        return HookResult(
            success=False,
            allowed=False,
            response=HookResponse(action="block", message=f"the hook `{name}` failed ({what})"),
            error=what,
        )

    def list_hooks(self, event: Optional[HookEvent] = None) -> Dict[str, List[str]]:
        """
        List registered hooks.

        Args:
            event: Filter by event (optional)

        Returns:
            Dict mapping event names to hook paths
        """
        result = {}

        events = [event] if event else list(HookEvent)

        for e in events:
            hooks = self._hooks.get(e, [])
            if hooks:
                result[e.value] = [str(h.script_path) for h in hooks]

        return result

    def clear(self) -> None:
        """Clear all registered hooks."""
        self._hooks.clear()
        self._python_hooks.clear()
        logger.info("Cleared all hooks")


_dispatcher: Optional[HookDispatcher] = None


def get_hook_dispatcher() -> HookDispatcher:
    """
    Get the global hook dispatcher instance.

    Returns:
        HookDispatcher singleton
    """
    global _dispatcher
    if _dispatcher is None:
        _dispatcher = HookDispatcher()
    return _dispatcher


def dispatch_session_start(session_id: str, data: Dict[str, Any]) -> HookResult:
    """Dispatch SESSION_START event."""
    payload = HookPayload(
        event=HookEvent.SESSION_START,
        session_id=session_id,
        data=data,
    )
    return get_hook_dispatcher().dispatch(HookEvent.SESSION_START, payload)


def dispatch_before_agent(
    session_id: str,
    prompt: str,
    context: str = "",
) -> HookResult:
    """Dispatch BEFORE_AGENT event."""
    payload = HookPayload(
        event=HookEvent.BEFORE_AGENT,
        session_id=session_id,
        data={"prompt": prompt, "context": context},
    )
    return get_hook_dispatcher().dispatch(HookEvent.BEFORE_AGENT, payload)


def dispatch_after_agent(session_id: str, prompt: str, response: str) -> HookResult:
    """Dispatch AFTER_AGENT event (the agent finished a request)."""
    payload = HookPayload(
        event=HookEvent.AFTER_AGENT,
        session_id=session_id,
        data={"prompt": prompt, "response": response},
    )
    return get_hook_dispatcher().dispatch(HookEvent.AFTER_AGENT, payload)


def dispatch_before_tool(
    session_id: str,
    tool_name: str,
    arguments: Dict[str, Any],
) -> HookResult:
    """Dispatch BEFORE_TOOL event."""
    payload = HookPayload(
        event=HookEvent.BEFORE_TOOL,
        session_id=session_id,
        data={"tool_name": tool_name, "arguments": arguments},
    )
    return get_hook_dispatcher().dispatch(HookEvent.BEFORE_TOOL, payload)


def dispatch_after_tool(
    session_id: str,
    tool_name: str,
    result: Any,
    success: bool = True,
) -> HookResult:
    """Dispatch AFTER_TOOL event."""
    payload = HookPayload(
        event=HookEvent.AFTER_TOOL,
        session_id=session_id,
        data={
            "tool_name": tool_name,
            "result": result,
            "success": success,
        },
    )
    return get_hook_dispatcher().dispatch(HookEvent.AFTER_TOOL, payload)


def dispatch_after_tool_failure(
    session_id: str, tool_name: str, arguments: Dict[str, Any], error: str
) -> HookResult:
    """Dispatch AFTER_TOOL_FAILURE: a tool call failed."""
    payload = HookPayload(
        event=HookEvent.AFTER_TOOL_FAILURE,
        session_id=session_id,
        data={"tool_name": tool_name, "arguments": arguments, "error": error},
    )
    return get_hook_dispatcher().dispatch(HookEvent.AFTER_TOOL_FAILURE, payload)


def dispatch_permission_request(
    session_id: str, tool_name: str, arguments: Dict[str, Any], reason: Optional[str]
) -> HookResult:
    """Dispatch PERMISSION_REQUEST: the user is about to be asked about a call."""
    payload = HookPayload(
        event=HookEvent.PERMISSION_REQUEST,
        session_id=session_id,
        data={"tool_name": tool_name, "arguments": arguments, "reason": reason or ""},
    )
    return get_hook_dispatcher().dispatch(HookEvent.PERMISSION_REQUEST, payload)


def dispatch_stop(session_id: str, prompt: str, response: str, continues: int) -> HookResult:
    """Dispatch STOP: the agent is about to finish; blocking sends it back to work."""
    payload = HookPayload(
        event=HookEvent.STOP,
        session_id=session_id,
        data={"prompt": prompt, "response": response, "continues_so_far": continues},
    )
    return get_hook_dispatcher().dispatch(HookEvent.STOP, payload)


def dispatch_subagent_stop(session_id: str, description: str, response: str) -> HookResult:
    """Dispatch SUBAGENT_STOP: a sub-agent finished its task."""
    payload = HookPayload(
        event=HookEvent.SUBAGENT_STOP,
        session_id=session_id,
        data={"description": description, "response": response},
    )
    return get_hook_dispatcher().dispatch(HookEvent.SUBAGENT_STOP, payload)


def dispatch_pre_compress(session_id: str, data: Dict[str, Any]) -> HookResult:
    """Dispatch PRE_COMPRESS: context is about to be cleared or summarized."""
    payload = HookPayload(event=HookEvent.PRE_COMPRESS, session_id=session_id, data=data)
    return get_hook_dispatcher().dispatch(HookEvent.PRE_COMPRESS, payload)


def dispatch_notification(session_id: str, message: str, data: Dict[str, Any]) -> HookResult:
    """Dispatch NOTIFICATION: Joshu needs the user (e.g. an approval)."""
    payload = HookPayload(
        event=HookEvent.NOTIFICATION,
        session_id=session_id,
        data={"message": message, **data},
    )
    return get_hook_dispatcher().dispatch(HookEvent.NOTIFICATION, payload)


def dispatch_session_end(session_id: str, data: Dict[str, Any]) -> HookResult:
    """Dispatch SESSION_END event."""
    payload = HookPayload(
        event=HookEvent.SESSION_END,
        session_id=session_id,
        data=data,
    )
    return get_hook_dispatcher().dispatch(HookEvent.SESSION_END, payload)


def configure_hooks_from_settings(settings: Dict[str, Any]) -> List[str]:
    """
    Register the hooks declared under `hooks:` in config.yaml.

    Replaces previously configured script/command hooks, so it is safe to call
    again after the configuration changes.

        hooks:
          before_tool:
            - python .joshu/hooks/check_tool.py
            - command: ./scripts/audit.sh
              timeout: 30

    Returns:
        Problems found (unknown events, malformed entries); valid entries are
        registered regardless.
    """
    dispatcher = get_hook_dispatcher()
    dispatcher.clear_script_hooks()
    problems = _register_hooks(dispatcher, settings or {}, "hooks")
    try:
        from joshu.core.plugins import plugin_hooks

        for name, hooks in plugin_hooks():
            problems += _register_hooks(dispatcher, hooks, f"plugin {name}: hooks")
    except Exception as e:  # a broken plugin must not stop the configured hooks
        problems.append(f"plugins: {e}")
    from joshu.core.claude_compat import project_hooks

    claude_hooks, claude_problems = project_hooks()
    problems += claude_problems
    problems += _register_hooks(dispatcher, claude_hooks, ".claude/settings.json: hooks")

    for problem in problems:
        logger.warning(f"Hook configuration: {problem}")
    return problems


def _register_hooks(dispatcher: Any, settings: Dict[str, Any], where: str) -> List[str]:
    """Register one `hooks:` mapping; the problems found."""
    problems: List[str] = []
    for event_name, entries in settings.items():
        try:
            event = HookEvent.from_string(str(event_name))
        except ValueError:
            valid = ", ".join(e.value for e in HookEvent)
            problems.append(f"unknown hook event '{event_name}' (valid: {valid})")
            continue

        if isinstance(entries, (str, dict)):
            entries = [entries]
        if not isinstance(entries, list):
            problems.append(f"{where}.{event_name} must be a list of commands")
            continue

        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                dispatcher.register_command_hook(event, entry.strip())
            elif isinstance(entry, dict) and str(entry.get("prompt", "")).strip():
                timeout = entry.get("timeout")
                dispatcher.register_prompt_hook(
                    event,
                    str(entry["prompt"]).strip(),
                    timeout=timeout if isinstance(timeout, int) and timeout > 0 else None,
                    matcher=str(entry["matcher"]) if entry.get("matcher") else None,
                )
            elif isinstance(entry, dict) and str(entry.get("url", "")).strip():
                url = str(entry["url"]).strip()
                timeout = entry.get("timeout")
                on_failure = str(entry.get("on_failure", "allow")).strip().lower()
                headers = entry.get("headers") or {}
                if not url.lower().startswith(("http://", "https://")):
                    problems.append(f"{where}.{event_name}: url must be http(s), not {url!r}")
                    continue
                if on_failure not in ("allow", "block") or not isinstance(headers, dict):
                    problems.append(
                        f"{where}.{event_name}: on_failure must be allow or block, "
                        "headers a mapping"
                    )
                    continue
                dispatcher.register_http_hook(
                    event,
                    url,
                    headers={str(k): str(v) for k, v in headers.items()},
                    timeout=timeout if isinstance(timeout, int) and timeout > 0 else None,
                    matcher=str(entry["matcher"]) if entry.get("matcher") else None,
                    on_failure=on_failure,
                )
            elif isinstance(entry, dict) and str(entry.get("command", "")).strip():
                timeout = entry.get("timeout")
                on_failure = str(entry.get("on_failure", "allow")).strip().lower()
                if on_failure not in ("allow", "block"):
                    problems.append(
                        f"{where}.{event_name}: on_failure must be allow or block, "
                        f"not {entry.get('on_failure')!r}"
                    )
                    continue
                dispatcher.register_command_hook(
                    event,
                    str(entry["command"]).strip(),
                    timeout=timeout if isinstance(timeout, int) and timeout > 0 else None,
                    matcher=str(entry["matcher"]) if entry.get("matcher") else None,
                    on_failure=on_failure,
                )
            else:
                problems.append(f"{where}.{event_name}: invalid entry {entry!r}")
    return problems
