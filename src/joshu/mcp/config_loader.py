"""Load MCP server configurations from mcp.json, config.yaml, and plugins."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict

from joshu.core.config import get_config_manager
from joshu.core.env_expand import expand_env_mapping
from joshu.core.paths import joshu_home
from joshu.mcp.schemas import MCPServerConfig

logger = logging.getLogger(__name__)


def _expand_env_vars(env_dict: Dict[str, Any]) -> Dict[str, Any]:
    """
    Expand environment variable references in env dict values.

    Supports ``${VAR_NAME}`` and ``${VAR_NAME:-default}`` syntax. If a bare
    ``${VAR_NAME}`` env var is not set, the original placeholder is kept so
    discovery can detect and skip unconfigured servers.

    Args:
        env_dict: Dictionary with potential ``${VAR}`` references.

    Returns:
        Dictionary with expanded values.
    """
    return expand_env_mapping(env_dict, keep_unresolved=True)


def load_mcp_servers_from_config() -> None:
    """
    Load MCP servers from configuration files into registry.

    Loads from:
    1. Standard mcp.json file (Claude Desktop / Claude Code compatible format)
    2. config.yaml mcp_servers section
    3. Installed plugin mcp_servers declarations
    """
    from joshu.mcp.registry import get_mcp_registry

    registry = get_mcp_registry()
    loaded_count = 0

    # First, try to load from mcp.json (standard format)
    loaded_count += _load_from_mcp_json(registry)

    # Then load from config.yaml (JoshuConfig format)
    config_manager = get_config_manager()
    mcp_servers = config_manager.get("mcp_servers", {}) or {}

    for name, server_config in mcp_servers.items():
        try:
            # Skip if already loaded from mcp.json
            if registry.get_server(name):
                continue
            registry.add_server_from_dict(name, server_config)
            logger.info(f"Loaded MCP server from config.yaml: {name}")
            loaded_count += 1
        except Exception as e:
            logger.error(f"Failed to load MCP server {name}: {e}")

    # Then the servers plugins declare (configured ones of the same name win)
    from joshu.core.plugins import plugin_mcp_servers

    for name, server_config in plugin_mcp_servers().items():
        try:
            if registry.get_server(name):
                continue
            registry.add_server_from_dict(name, server_config)
            logger.info(f"Loaded MCP server from a plugin: {name}")
            loaded_count += 1
        except Exception as e:
            logger.error(f"Failed to load plugin MCP server {name}: {e}")

    if loaded_count == 0:
        logger.debug("No MCP servers in configuration")


def _load_from_mcp_json(registry: Any) -> int:
    """
    Load MCP servers from standard mcp.json file.

    Supports Claude Desktop / Claude Code compatible format:
    {
      "mcpServers": {
        "server-name": {
          "command": "...",
          "args": [...],
          "env": {...}
        }
      }
    }

    Returns:
        Number of servers loaded.
    """
    # Look for mcp.json in multiple locations
    search_paths = [
        Path(__file__).resolve().parents[3] / "config" / "mcp.json",  # project/config/mcp.json
        joshu_home() / "mcp.json",  # ~/.joshu/mcp.json (or $JOSHU_HOME/mcp.json)
        Path.cwd() / "mcp.json",  # current directory
    ]

    loaded_count = 0

    for mcp_json_path in search_paths:
        if mcp_json_path.exists():
            try:
                with open(mcp_json_path, "r", encoding="utf-8") as f:
                    mcp_config = json.load(f)

                servers = mcp_config.get("mcpServers", {})
                if not isinstance(servers, dict):
                    logger.error(f"Invalid mcpServers section in {mcp_json_path}")
                    continue

                for name, server_config in servers.items():
                    try:
                        if not isinstance(server_config, dict):
                            raise ValueError("Server configuration must be a JSON object")
                        data = dict(server_config)
                        if isinstance(data.get("env"), dict):
                            data["env"] = _expand_env_vars(data["env"])
                        config = MCPServerConfig.from_dict(name, data)
                        if registry.add_server(config):
                            logger.info(f"Loaded MCP server from {mcp_json_path}: {name}")
                            loaded_count += 1
                    except Exception as e:
                        logger.error(f"Failed to load MCP server {name} from mcp.json: {e}")

                # Only load from first found mcp.json
                if loaded_count > 0:
                    logger.debug(f"Loaded {loaded_count} MCP servers from {mcp_json_path}")
                    break

            except json.JSONDecodeError as e:
                logger.error(f"Invalid JSON in {mcp_json_path}: {e}")
            except Exception as e:
                logger.error(f"Failed to read {mcp_json_path}: {e}")

    return loaded_count
