"""
MCP Tool Discovery.

Discovers tools from connected MCP servers and registers them
with the Joshu tool registry.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set, Tuple, TypeVar

from joshu.mcp.exceptions import MCPToolExecutionError
from joshu.mcp.loop import run as run_on_mcp_loop
from joshu.mcp.registry import MCPServerRegistry, get_mcp_registry
from joshu.mcp.schemas import (
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerConfig,
    MCPToolDefinition,
)
from joshu.mcp.security import (
    is_tool_allowed,
    resolve_conflict,
    sanitize_description,
    sanitize_schema,
    sanitize_tool_name,
    validate_tool_definition,
)

logger = logging.getLogger(__name__)

T = TypeVar("T")

_UNRESOLVED_ENV_VAR = re.compile(r"\$\{([^}]+)\}")


def _unresolved_env_vars(server_config: MCPServerConfig) -> List[str]:
    """Return names of any unresolved `${VAR}` placeholders in a server config."""
    values: List[str] = []
    if server_config.command:
        values.append(server_config.command)
    if server_config.url:
        values.append(server_config.url)
    values.extend(a for a in server_config.args if isinstance(a, str))
    values.extend(v for v in server_config.env.values() if isinstance(v, str))

    missing: List[str] = []
    for value in values:
        for match in _UNRESOLVED_ENV_VAR.finditer(value):
            var_name = match.group(1)
            if var_name not in missing:
                missing.append(var_name)
    return missing


class DiscoveredMCPTool:
    """
    Wrapper for an MCP tool that integrates with Joshu's tool system.

    Acts as a bridge between MCP tools and Joshu's ToolSpec format,
    handling async execution and result formatting.
    """

    def __init__(
        self,
        definition: MCPToolDefinition,
        registry: MCPServerRegistry,
    ):
        """
        Initialize discovered tool.

        Args:
            definition: MCP tool definition.
            registry: Server registry for transport access.
        """
        self.definition = definition
        self.registry = registry
        self._sanitized_name: Optional[str] = None

    @property
    def name(self) -> str:
        """Get the original tool name."""
        return self.definition.name

    @property
    def sanitized_name(self) -> str:
        """Get the sanitized tool name."""
        if self._sanitized_name is None:
            self._sanitized_name = sanitize_tool_name(
                self.definition.name,
                self.definition.server_name or "",
            )
        return self._sanitized_name

    @property
    def server_name(self) -> str:
        """Get the server name."""
        return self.definition.server_name or ""

    @property
    def description(self) -> str:
        """Get sanitized description."""
        return sanitize_description(self.definition.description)

    @property
    def parameters(self) -> Dict[str, Any]:
        """Get sanitized parameters schema."""
        return sanitize_schema(self.definition.parameters)

    async def execute(self, **arguments: Any) -> Dict[str, Any]:
        """
        Execute the MCP tool.

        Args:
            **arguments: Tool arguments.

        Returns:
            Execution result dictionary.
        """
        if not self.server_name:
            return {
                "success": False,
                "error": "Tool has no associated server",
            }

        transport = self.registry.get_transport(self.server_name)
        if not transport:
            return {
                "success": False,
                "error": f"Server '{self.server_name}' not connected",
            }

        try:
            result = await transport.call_tool(self.name, arguments)
            return result.to_dict()
        except MCPToolExecutionError as e:
            return {
                "success": False,
                "error": str(e),
                "tool_name": self.name,
                "server_name": self.server_name,
            }
        except Exception as e:
            logger.error(f"Unexpected error executing MCP tool {self.name}: {e}")
            return {
                "success": False,
                "error": f"Unexpected error: {str(e)}",
            }

    def __call__(self, **arguments: Any) -> Dict[str, Any]:
        """Synchronous wrapper for tool execution."""
        # On the shared MCP loop: the server's connection lives there
        return run_on_mcp_loop(self.execute(**arguments))

    def to_tool_spec_dict(self) -> Dict[str, Any]:
        """
        Convert to a dictionary suitable for ToolSpec creation.

        Returns:
            Dictionary with name, description, parameters, function.
        """
        return {
            "name": self.sanitized_name,
            "description": self.description,
            "parameters": self.parameters,
            "function": self,  # Callable
            "enabled": True,
            "requires_approval": False,
            "source": "mcp",
            "server_name": self.server_name,
        }


async def _ensure_connected_transport(
    server_config: MCPServerConfig,
    registry: MCPServerRegistry,
    connect_if_needed: bool,
) -> Optional[Any]:
    """Connect to a server if requested and return its transport, or None."""
    if connect_if_needed and not registry.is_connected(server_config.name):
        try:
            await registry.connect_server(server_config.name)
        except Exception as e:
            logger.error(f"Failed to connect to {server_config.name}: {e}")
            return None

    if not connect_if_needed and not registry.is_connected(server_config.name):
        return None

    return registry.get_transport(server_config.name)


async def _discover_server_tools(
    server_config: MCPServerConfig,
    registry: MCPServerRegistry,
    connect_if_needed: bool,
) -> List[DiscoveredMCPTool]:
    """Connect (if needed) and discover allowed, valid tools from one MCP server."""
    transport = await _ensure_connected_transport(server_config, registry, connect_if_needed)
    if not transport:
        logger.warning(f"No transport for {server_config.name}")
        return []

    discovered: List[DiscoveredMCPTool] = []
    try:
        server_tools = await transport.list_tools()

        for tool_def in server_tools:
            if not is_tool_allowed(
                tool_def.name,
                server_config.include_tools,
                server_config.exclude_tools,
            ):
                logger.debug(f"Tool '{tool_def.name}' filtered out by config")
                continue

            if not validate_tool_definition(tool_def):
                logger.warning(f"Invalid tool definition: {tool_def.name}")
                continue

            discovered.append(DiscoveredMCPTool(tool_def, registry))

        logger.info(f"Discovered {len(server_tools)} tools from {server_config.name}")
    except Exception as e:
        logger.error(f"Failed to discover tools from {server_config.name}: {e}")

    return discovered


async def discover_mcp_tools(
    registry: Optional[MCPServerRegistry] = None,
    connect_if_needed: bool = True,
    servers: Optional[List[str]] = None,
) -> List[DiscoveredMCPTool]:
    """
    Discover tools from all configured MCP servers.

    Args:
        registry: MCP server registry (uses global if None).
        connect_if_needed: Connect to servers if not already connected.
        servers: Only these servers (default: all)

    Returns:
        List of discovered tools.
    """
    if registry is None:
        registry = get_mcp_registry()

    eligible: List[MCPServerConfig] = []
    for server_config in registry.list_servers():
        if servers is not None and server_config.name not in servers:
            continue
        if not server_config.enabled:
            logger.debug(f"Skipping disabled server: {server_config.name}")
            continue
        missing_vars = _unresolved_env_vars(server_config)
        if missing_vars:
            logger.info(
                f"Skipping MCP server '{server_config.name}': unresolved environment variable(s): "
                f"{', '.join(missing_vars)}"
            )
            continue
        eligible.append(server_config)

    if not eligible:
        return []

    results = await asyncio.gather(
        *(_discover_server_tools(sc, registry, connect_if_needed) for sc in eligible),
        return_exceptions=True,
    )

    tools: List[DiscoveredMCPTool] = []
    for server_config, result in zip(eligible, results):
        if isinstance(result, BaseException):
            logger.error(f"Failed to discover tools from {server_config.name}: {result}")
            continue
        tools.extend(result)

    return tools


async def register_mcp_tools_with_joshu(
    tools: Optional[List[DiscoveredMCPTool]] = None,
    registry: Optional[MCPServerRegistry] = None,
    servers: Optional[List[str]] = None,
) -> int:
    """
    Register discovered MCP tools with Joshu's ToolRegistry.

    Args:
        tools: Pre-discovered tools (discovers if None).
        registry: MCP registry (uses global if None).

    Returns:
        Number of tools registered.
    """
    from joshu.core.tool_registry import ToolRegistry, ToolSpec

    if tools is None:
        tools = await discover_mcp_tools(registry, servers=servers)

    tool_registry = ToolRegistry()
    existing_names: Set[str] = set(tool_registry.list_tools())
    registered_count = 0

    for mcp_tool in tools:
        try:
            # Resolve naming conflicts
            final_name = resolve_conflict(
                mcp_tool.definition,
                existing_names,
                strategy="namespace",
            )

            # Create ToolSpec
            spec = ToolSpec(
                name=final_name,
                description=mcp_tool.description,
                parameters=mcp_tool.parameters,
                function=mcp_tool,
                enabled=True,
                requires_approval=True,  # external tools: ask before running
                external=True,
            )

            if tool_registry.register(spec):
                existing_names.add(final_name)
                registered_count += 1
                logger.debug(f"Registered MCP tool: {final_name}")

        except Exception as e:
            logger.error(f"Failed to register tool {mcp_tool.name}: {e}")

    logger.info(f"Registered {registered_count} MCP tools")
    return registered_count


def discover_tools_sync(
    registry: Optional[MCPServerRegistry] = None,
) -> List[DiscoveredMCPTool]:
    """
    Synchronous wrapper for tool discovery.

    Args:
        registry: MCP server registry.

    Returns:
        List of discovered tools.
    """
    return run_on_mcp_loop(discover_mcp_tools(registry))


# Routing caches populated during discovery so read_mcp_resource / invoke_mcp_prompt
# don't re-run full discovery across all servers on every call.
_resource_server_cache: Dict[str, str] = {}
_prompt_server_cache: Dict[str, str] = {}


async def _discover_items(
    registry: Optional[MCPServerRegistry],
    connect_if_needed: bool,
    kind: str,
    fetch: Callable[[Any], Awaitable[List[T]]],
    cache: Dict[str, str],
    cache_key: Callable[[T], str],
) -> List[T]:
    """Concurrently discover resources or prompts across enabled/connected servers."""
    if registry is None:
        registry = get_mcp_registry()

    targets: List[Tuple[str, Optional[MCPServerConfig], Optional[Any]]] = []
    seen: Set[str] = set()
    for server_config in registry.list_servers():
        if not server_config.enabled:
            continue
        targets.append((server_config.name, server_config, None))
        seen.add(server_config.name)

    if not connect_if_needed:
        connected = registry.get_connected_transports()
        if isinstance(connected, dict):
            for name, transport in connected.items():
                if name not in seen:
                    targets.append((name, None, transport))
                    seen.add(name)

    if not targets:
        return []

    async def _discover_one(
        name: str,
        server_config: Optional[MCPServerConfig],
        direct_transport: Optional[Any],
    ) -> List[T]:
        if direct_transport is not None:
            transport = direct_transport
        elif server_config is not None:
            transport = await _ensure_connected_transport(
                server_config, registry, connect_if_needed
            )
        else:
            transport = None
        if not transport:
            return []

        try:
            items = list((await fetch(transport)) or [])
            for item in items:
                server_name = getattr(item, "server_name", None)
                if not server_name:
                    try:
                        setattr(item, "server_name", name)
                    except Exception:
                        pass
                    server_name = name
                cache[cache_key(item)] = server_name
            logger.info(f"Discovered {len(items)} {kind} from {name}")
            return items
        except Exception as e:
            logger.error(f"Failed to discover {kind} from {name}: {e}")
            return []

    batches = await asyncio.gather(
        *(_discover_one(name, sc, tr) for name, sc, tr in targets),
        return_exceptions=True,
    )
    discovered: List[T] = []
    for batch in batches:
        if isinstance(batch, list):
            discovered.extend(batch)
    return discovered


async def discover_mcp_resources(
    registry: Optional[MCPServerRegistry] = None,
    connect_if_needed: bool = True,
) -> List["MCPResourceDefinition"]:
    """
    Discover resources from all configured MCP servers concurrently.

    Args:
        registry: MCP server registry (uses global if None).
        connect_if_needed: Connect to servers if not already connected.

    Returns:
        List of discovered resources.
    """
    return await _discover_items(
        registry=registry,
        connect_if_needed=connect_if_needed,
        kind="resources",
        fetch=lambda transport: transport.list_resources(),
        cache=_resource_server_cache,
        cache_key=lambda res: res.uri,
    )


async def discover_mcp_prompts(
    registry: Optional[MCPServerRegistry] = None,
    connect_if_needed: bool = True,
) -> List["MCPPromptDefinition"]:
    """
    Discover prompts from all configured MCP servers concurrently.

    Args:
        registry: MCP server registry (uses global if None).
        connect_if_needed: Connect to servers if not already connected.

    Returns:
        List of discovered prompts.
    """
    return await _discover_items(
        registry=registry,
        connect_if_needed=connect_if_needed,
        kind="prompts",
        fetch=lambda transport: transport.list_prompts(),
        cache=_prompt_server_cache,
        cache_key=lambda prompt: prompt.name,
    )


async def read_mcp_resource(
    uri: str,
    registry: Optional[MCPServerRegistry] = None,
    *,
    server_name: Optional[str] = None,
    raise_on_error: bool = False,
) -> Optional[Any]:
    """
    Read a resource by URI from the appropriate MCP server.

    Args:
        uri: Resource URI to read.
        registry: MCP server registry (uses global if None).
        server_name: Optional explicit server name (skips cache/discovery lookup).
        raise_on_error: Re-raise transport read errors instead of returning None.

    Returns:
        Resource content or None if not found.
    """
    if registry is None:
        registry = get_mcp_registry()

    if server_name is not None:
        transport = registry.get_transport(server_name)
        if not transport or not getattr(transport, "is_connected", True):
            return None
        try:
            content = await transport.read_resource(uri)
            _resource_server_cache[uri] = server_name
            return content
        except Exception as e:
            logger.error(f"Failed to read resource {uri} from {server_name}: {e}")
            if raise_on_error:
                raise
            return None

    cached_server = _resource_server_cache.get(uri)
    if cached_server:
        transport = registry.get_transport(cached_server)
        if transport:
            try:
                return await transport.read_resource(uri)
            except Exception as e:
                logger.error(f"Failed to read cached resource {uri} from {cached_server}: {e}")
                _resource_server_cache.pop(uri, None)

    # Find which server has this resource
    resources = await discover_mcp_resources(registry)

    for resource in resources:
        if resource.uri == uri and resource.server_name:
            transport = registry.get_transport(resource.server_name)
            if transport:
                try:
                    return await transport.read_resource(uri)
                except Exception as e:
                    logger.error(f"Failed to read resource {uri}: {e}")

    return None


async def invoke_mcp_prompt(
    name: str,
    arguments: Optional[Dict[str, Any]] = None,
    registry: Optional[MCPServerRegistry] = None,
    *,
    server_name: Optional[str] = None,
    raise_on_error: bool = False,
) -> Optional[str]:
    """
    Invoke a prompt from an MCP server.

    Args:
        name: Prompt name.
        arguments: Prompt arguments.
        registry: MCP server registry (uses global if None).
        server_name: Optional explicit server name (skips cache/discovery lookup).
        raise_on_error: Re-raise transport invocation errors instead of returning None.

    Returns:
        Prompt content or None if not found.
    """
    if registry is None:
        registry = get_mcp_registry()

    if server_name is not None:
        transport = registry.get_transport(server_name)
        if not transport or not getattr(transport, "is_connected", True):
            return None
        try:
            content = await transport.get_prompt(name, arguments)
            _prompt_server_cache[name] = server_name
            return content
        except Exception as e:
            logger.error(f"Failed to invoke prompt {name} on {server_name}: {e}")
            if raise_on_error:
                raise
            return None

    cached_server = _prompt_server_cache.get(name)
    if cached_server:
        transport = registry.get_transport(cached_server)
        if transport:
            try:
                return await transport.get_prompt(name, arguments)
            except Exception as e:
                logger.error(f"Failed to invoke cached prompt {name} on {cached_server}: {e}")
                _prompt_server_cache.pop(name, None)

    # Find which server has this prompt
    prompts = await discover_mcp_prompts(registry)

    for prompt in prompts:
        if prompt.name == name and prompt.server_name:
            transport = registry.get_transport(prompt.server_name)
            if transport:
                try:
                    return await transport.get_prompt(name, arguments)
                except Exception as e:
                    logger.error(f"Failed to invoke prompt {name}: {e}")

    return None
