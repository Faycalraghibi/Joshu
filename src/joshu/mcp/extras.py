"""
MCP prompts and resources.

- Prompts become slash commands: `/server:prompt [arguments]` fetches the
  prompt from the server and runs it. Arguments are `key=value` pairs, or plain
  text that fills the prompt's arguments in order (the last one takes the rest).
- Resources are attached with `@server:uri` in a message: the resource's
  content is added for the model.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shlex
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from joshu.mcp.discovery import (
    discover_mcp_prompts,
    discover_mcp_resources,
    invoke_mcp_prompt,
    read_mcp_resource,
)
from joshu.mcp.loop import run as run_on_mcp_loop

logger = logging.getLogger(__name__)

MAX_RESOURCE_CHARS = 40_000
# @server:uri — the server must be a configured MCP server (so C:\path isn't one)
_RESOURCE_REF = re.compile(r"(?<![\w@])@([A-Za-z0-9_.-]+):(\S+)")


@dataclass
class PromptInfo:
    server: str
    name: str
    description: str
    arguments: List[Dict[str, Any]]

    @property
    def command(self) -> str:
        return f"{self.server}:{self.name}"


def _run(coro: Any) -> Any:
    """Run an MCP coroutine from synchronous code (as MCP tool calls do)."""
    return run_on_mcp_loop(coro)


def _registry() -> Optional[Any]:
    try:
        from joshu.mcp.registry import get_mcp_registry

        return get_mcp_registry()
    except Exception:
        return None


def _transports() -> Dict[str, Any]:
    registry = _registry()
    if registry is None:
        return {}
    try:
        return registry.get_connected_transports()
    except Exception:
        return {}


def list_prompts() -> List[PromptInfo]:
    """Prompts offered by the connected MCP servers."""
    registry = _registry()
    if registry is None:
        return []
    try:
        prompts = _run(discover_mcp_prompts(registry=registry, connect_if_needed=False))
    except Exception as e:
        logger.debug(f"Listing MCP prompts failed: {e}")
        return []
    return [
        PromptInfo(
            prompt.server_name or "",
            prompt.name,
            prompt.description or "",
            list(prompt.arguments or []),
        )
        for prompt in prompts or []
    ]


def find_prompt(command: str) -> Optional[PromptInfo]:
    """The prompt for `server:name` (with or without a leading slash)."""
    command = command.lstrip("/")
    return next((p for p in list_prompts() if p.command == command), None)


def parse_prompt_arguments(prompt: PromptInfo, text: str) -> Dict[str, str]:
    """`key=value` pairs, or plain words filling the arguments in order."""
    names = [str(a.get("name")) for a in prompt.arguments if a.get("name")]
    text = text.strip()
    if not text or not names:
        return {}
    try:
        words = shlex.split(text)
    except ValueError:
        words = text.split()
    if all("=" in w for w in words):
        return dict(w.split("=", 1) for w in words)
    values: Dict[str, str] = {}
    for index, name in enumerate(names):
        if index >= len(words):
            break
        values[name] = " ".join(words[index:]) if index == len(names) - 1 else words[index]
    return values


def get_prompt_text(prompt: PromptInfo, arguments: Dict[str, str]) -> str:
    """The prompt's text from the server.

    Raises:
        ValueError: a required argument is missing or the server has no text for it.
    """
    missing = [
        str(a["name"])
        for a in prompt.arguments
        if a.get("required") and a.get("name") not in arguments
    ]
    if missing:
        raise ValueError(f"/{prompt.command} needs: {', '.join(missing)}")
    registry = _registry()
    if registry is None or prompt.server not in _transports():
        raise ValueError(f"MCP server '{prompt.server}' is not connected")
    text = _run(
        invoke_mcp_prompt(
            prompt.name,
            arguments,
            registry=registry,
            server_name=prompt.server,
            raise_on_error=True,
        )
    )
    if not text:
        raise ValueError(f"/{prompt.command} returned no text")
    return text


def list_resources() -> List[Tuple[str, Any]]:
    """(server, resource definition) for every resource the connected servers list."""
    registry = _registry()
    if registry is None:
        return []
    try:
        resources = _run(discover_mcp_resources(registry=registry, connect_if_needed=False))
    except Exception as e:
        logger.debug(f"Listing MCP resources failed: {e}")
        return []
    return [(resource.server_name or "", resource) for resource in resources or []]


def expand_resource_refs(text: str) -> Tuple[str, List[str]]:
    """
    Attach `@server:uri` resources: returns the text with each reference
    replaced by `[resource: server:uri]`, plus the attachments to add.
    References to unknown servers are left as they are.
    """
    registry = _registry()
    transports = _transports()
    if registry is None or not transports or "@" not in text:
        return text, []

    targets = [
        (match.group(1), match.group(2).rstrip(".,;:!?)"))
        for match in _RESOURCE_REF.finditer(text)
        if match.group(1) in transports
    ]
    if not targets:
        return text, []

    async def _read_all() -> List[Any]:
        return await asyncio.gather(
            *(
                read_mcp_resource(
                    uri,
                    registry=registry,
                    server_name=server,
                    raise_on_error=True,
                )
                for server, uri in targets
            ),
            return_exceptions=True,
        )

    results = iter(_run(_read_all()))
    attachments: List[str] = []

    def replace(match: "re.Match[str]") -> str:
        server, raw = match.group(1), match.group(2)
        uri = raw.rstrip(".,;:!?)")
        trailing = raw[len(uri) :]  # punctuation after the reference stays in the text
        if server not in transports:
            return match.group(0)
        outcome = next(results)
        if isinstance(outcome, BaseException):
            attachments.append(f"[Resource {server}:{uri} could not be read: {outcome}]")
            return f"[resource: {server}:{uri}]{trailing}"
        body = outcome if isinstance(outcome, str) else str(outcome)
        if len(body) > MAX_RESOURCE_CHARS:
            body = body[:MAX_RESOURCE_CHARS] + "\n[... truncated]"
        attachments.append(f"[Resource {server}:{uri}]\n{body}")
        return f"[resource: {server}:{uri}]{trailing}"

    return _RESOURCE_REF.sub(replace, text), attachments


def with_resources(text: str) -> str:
    """The message with its @server:uri resources attached after it."""
    expanded, attachments = expand_resource_refs(text)
    if not attachments:
        return text
    return expanded + "\n\n" + "\n\n".join(attachments)
