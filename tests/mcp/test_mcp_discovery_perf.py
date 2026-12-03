"""Tests for parallel MCP resource/prompt discovery and routing caches."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock

from joshu.mcp import discovery
from joshu.mcp.schemas import (
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerConfig,
)


def _make_fake_registry(delay: float = 0.15):
    registry = MagicMock()
    s1 = MCPServerConfig(name="srv1", enabled=True, command="echo")
    s2 = MCPServerConfig(name="srv2", enabled=True, command="echo")
    registry.list_servers.return_value = [s1, s2]
    registry.is_connected.return_value = True

    t1 = MagicMock()
    t2 = MagicMock()

    async def list_res_1():
        await asyncio.sleep(delay)
        return [MCPResourceDefinition(uri="res://one", name="one", server_name="srv1")]

    async def list_res_2():
        await asyncio.sleep(delay)
        return [MCPResourceDefinition(uri="res://two", name="two", server_name="srv2")]

    async def list_pr_1():
        await asyncio.sleep(delay)
        return [MCPPromptDefinition(name="p1", description="d1", server_name="srv1")]

    async def list_pr_2():
        await asyncio.sleep(delay)
        return [MCPPromptDefinition(name="p2", description="d2", server_name="srv2")]

    t1.list_resources = AsyncMock(side_effect=list_res_1)
    t2.list_resources = AsyncMock(side_effect=list_res_2)
    t1.read_resource = AsyncMock(return_value="body-one")
    t2.read_resource = AsyncMock(return_value="body-two")

    t1.list_prompts = AsyncMock(side_effect=list_pr_1)
    t2.list_prompts = AsyncMock(side_effect=list_pr_2)
    t1.get_prompt = AsyncMock(return_value="prompt-one")
    t2.get_prompt = AsyncMock(return_value="prompt-two")

    transports = {"srv1": t1, "srv2": t2}
    registry.get_transport.side_effect = lambda name: transports.get(name)
    return registry, t1, t2


def test_discover_resources_and_prompts_run_in_parallel():
    async def _run():
        registry, _, _ = _make_fake_registry(delay=0.15)

        t0 = time.monotonic()
        resources = await discovery.discover_mcp_resources(registry)
        dt_res = time.monotonic() - t0
        assert {r.uri for r in resources} == {"res://one", "res://two"}
        assert dt_res < 0.28  # parallel (~0.15s), not sequential (~0.30s)

        t0 = time.monotonic()
        prompts = await discovery.discover_mcp_prompts(registry)
        dt_pr = time.monotonic() - t0
        assert {p.name for p in prompts} == {"p1", "p2"}
        assert dt_pr < 0.28

    asyncio.run(_run())


def test_read_resource_and_invoke_prompt_use_routing_cache():
    async def _run():
        registry, t1, t2 = _make_fake_registry(delay=0.0)
        discovery._resource_server_cache.clear()
        discovery._prompt_server_cache.clear()

        assert await discovery.read_mcp_resource("res://one", registry) == "body-one"
        assert await discovery.read_mcp_resource("res://one", registry) == "body-one"
        assert t1.list_resources.await_count == 1
        assert t2.list_resources.await_count == 1

        assert await discovery.invoke_mcp_prompt("p2", None, registry) == "prompt-two"
        assert await discovery.invoke_mcp_prompt("p2", None, registry) == "prompt-two"
        assert t1.list_prompts.await_count == 1
        assert t2.list_prompts.await_count == 1

    asyncio.run(_run())
