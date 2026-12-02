"""Managed settings: auto mode off, administrator's rules only, MCP server lists."""

import pytest
import yaml

from joshu.core import config as config_module
from joshu.core.config import ConfigManager, managed_settings_path, user_config_path
from joshu.core.permissions import PermissionManager, PermissionMode
from joshu.mcp.registry import MCPServerRegistry, mcp_server_allowed
from joshu.mcp.schemas import MCPServerConfig, TransportType


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data), encoding="utf-8")


@pytest.fixture
def managed(tmp_path, monkeypatch):
    monkeypatch.setattr(config_module, "install_config_path", lambda: tmp_path / "none.yaml")
    monkeypatch.chdir(tmp_path)
    return managed_settings_path()


def install(monkeypatch):
    manager = ConfigManager()
    monkeypatch.setattr(config_module, "_config_manager_instance", manager)
    return manager


# ------------------------------------------------------------ auto mode


def test_no_auto_mode(managed, monkeypatch):
    write(user_config_path(), {"permission_mode": "auto"})
    write(managed, {"allow_auto_mode": False})
    manager = install(monkeypatch)

    assert manager.get("permission_mode") == "default"
    assert manager.set("permission_mode", "auto") is False
    assert "auto mode" in manager.locked_reason("permission_mode", "auto")
    permissions = PermissionManager(PermissionMode.AUTO)
    assert permissions.mode == PermissionMode.DEFAULT and permissions.auto_refused


def test_auto_mode_works_without_it(managed, monkeypatch):
    install(monkeypatch)

    assert PermissionManager(PermissionMode.AUTO).mode == PermissionMode.AUTO


# --------------------------------------------------- managed rules only


def test_only_the_administrators_rules(managed, monkeypatch):
    write(user_config_path(), {"permissions": {"allow": ["run_shell_command"]}})
    write(
        managed,
        {"managed_rules_only": True, "permissions": {"deny": ["web_fetch"]}},
    )
    manager = install(monkeypatch)

    assert manager.get("permissions") == {"deny": ["web_fetch"]}
    assert manager.set("permissions", {"allow": ["read_file"]}) is False
    assert "administrator" in manager.locked_reason("permissions")


def test_rules_only_ignores_saved_approvals(managed, monkeypatch, tmp_path):
    approvals = tmp_path / "approvals.json"
    saver = PermissionManager(PermissionMode.DEFAULT, approvals_file=approvals)
    saver._remember("run_shell_command", {"command": "npm test"}, save=True)
    assert approvals.is_file()
    write(managed, {"managed_rules_only": True})
    install(monkeypatch)

    permissions = PermissionManager(PermissionMode.DEFAULT, approvals_file=approvals)

    assert not permissions._always_allowed_commands and not permissions._always_allowed_tools
    assert permissions.approvals_file is None  # nothing offered to save either


def test_without_it_user_rules_stay(managed, monkeypatch):
    write(user_config_path(), {"permissions": {"allow": ["read_file"]}})
    write(managed, {"permissions": {"deny": ["web_fetch"]}})

    assert install(monkeypatch).get("permissions")["allow"] == ["read_file"]


# ------------------------------------------------------------ MCP servers


def stdio(name, command="npx", args=()):
    return MCPServerConfig(
        name=name, transport=TransportType.STDIO, command=command, args=list(args)
    )


def http(name, url):
    return MCPServerConfig(name=name, transport=TransportType.HTTP, url=url)


def test_allowlist_by_name_command_or_url(managed, monkeypatch):
    write(
        managed,
        {
            "mcp_allowed_servers": [
                "github",
                "command:npx -y @modelcontextprotocol/*",
                "url:https://*.example.com/*",
            ]
        },
    )
    install(monkeypatch)

    assert mcp_server_allowed(stdio("github"))
    assert mcp_server_allowed(
        stdio("fs", args=["-y", "@modelcontextprotocol/server-filesystem", "."])
    )
    assert mcp_server_allowed(http("docs", "https://mcp.example.com/sse"))
    assert not mcp_server_allowed(stdio("other", command="python", args=["srv.py"]))
    assert not mcp_server_allowed(http("evil", "https://evil.com/mcp"))


def test_denylist_wins(managed, monkeypatch):
    write(managed, {"mcp_allowed_servers": ["*"], "mcp_denied_servers": ["url:*evil.com*"]})
    install(monkeypatch)

    assert mcp_server_allowed(stdio("anything"))
    assert not mcp_server_allowed(http("x", "https://evil.com/mcp"))


def test_no_lists_allow_everything(managed, monkeypatch):
    install(monkeypatch)

    assert mcp_server_allowed(stdio("anything"))


def test_the_registry_skips_servers_not_allowed(managed, monkeypatch):
    write(managed, {"mcp_allowed_servers": ["github"]})
    install(monkeypatch)
    registry = MCPServerRegistry()
    registry._servers.clear()

    assert registry.add_server(stdio("github")) is True
    assert registry.add_server(stdio("other")) is False
    assert list(registry._servers) == ["github"]
    registry._servers.clear()
