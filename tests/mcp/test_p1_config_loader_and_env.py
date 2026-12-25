"""Phase 1 tests: layer boundary enforcement, shared env expansion, and MCP config_loader."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from joshu.core.env_expand import expand_env_mapping, expand_headers, expand_variables
from joshu.mcp import config_loader
from joshu.mcp.registry import MCPServerRegistry
from joshu.mcp.schemas import TransportType
from joshu.mcp.transports import http as mcp_http
from joshu.ui.cli_handlers import mcp_handler

REPO_ROOT = Path(__file__).resolve().parents[2]


def _imported_modules(path: Path) -> set[str]:
    """Collect every imported module name (top-level and lazy/function-local) via AST."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


@pytest.fixture
def fresh_registry():
    MCPServerRegistry._instance = None
    reg = MCPServerRegistry()
    reg._servers.clear()
    yield reg
    reg._servers.clear()
    MCPServerRegistry._instance = None


# ------------------------------------------------------------------ layer boundaries


def test_mcp_startup_has_zero_ui_imports():
    imports = _imported_modules(REPO_ROOT / "src" / "joshu" / "mcp" / "startup.py")
    ui_imports = [m for m in imports if m == "joshu.ui" or m.startswith("joshu.ui.")]
    assert ui_imports == [], f"mcp/startup.py must not import joshu.ui: {ui_imports}"


def test_mcp_config_loader_has_zero_ui_imports():
    imports = _imported_modules(REPO_ROOT / "src" / "joshu" / "mcp" / "config_loader.py")
    ui_imports = [m for m in imports if m == "joshu.ui" or m.startswith("joshu.ui.")]
    assert ui_imports == [], f"mcp/config_loader.py must not import joshu.ui: {ui_imports}"


def test_hooks_dispatcher_has_zero_mcp_imports():
    imports = _imported_modules(REPO_ROOT / "src" / "joshu" / "hooks" / "dispatcher.py")
    mcp_imports = [m for m in imports if m == "joshu.mcp" or m.startswith("joshu.mcp.")]
    assert mcp_imports == [], f"hooks/dispatcher.py must not import joshu.mcp: {mcp_imports}"


# ------------------------------------------------------------------ env_expand


def test_expand_variables_basic_and_defaults(monkeypatch):
    monkeypatch.setenv("P1_TOKEN", "secret123")
    monkeypatch.setenv("P1_EMPTY", "")
    monkeypatch.delenv("P1_MISSING", raising=False)

    assert expand_variables("Bearer ${P1_TOKEN}") == "Bearer secret123"
    assert expand_variables("Bearer ${P1_MISSING}") == "Bearer "
    assert expand_variables("Bearer ${P1_MISSING}", keep_unresolved=True) == "Bearer ${P1_MISSING}"
    assert expand_variables("val=${P1_EMPTY}", keep_unresolved=True) == "val="

    # ${VAR:-default}: uses default when unset or empty, env value when non-empty
    assert expand_variables("${P1_TOKEN:-fallback}") == "secret123"
    assert expand_variables("${P1_MISSING:-fallback}") == "fallback"
    assert expand_variables("${P1_EMPTY:-fallback}") == "fallback"
    assert expand_variables("${P1_MISSING:-}") == ""

    # Multiple expansions and invalid variable syntax left intact
    assert expand_variables("${P1_TOKEN}:${P1_MISSING:-dev}:${123INVALID}") == (
        "secret123:dev:${123INVALID}"
    )


def test_http_transport_reexports_expand_variables(monkeypatch):
    monkeypatch.setenv("P1_HTTP_VAR", "ok")
    monkeypatch.delenv("P1_HTTP_UNSET", raising=False)

    assert mcp_http.expand_variables is expand_variables
    assert mcp_http.expand_variables("X-${P1_HTTP_VAR}-${P1_HTTP_UNSET}") == "X-ok-"
    assert mcp_http.expand_variables("${P1_HTTP_UNSET:-default}") == "default"


def test_expand_headers_and_env_mapping(monkeypatch):
    monkeypatch.setenv("P1_KEY", "abc")
    monkeypatch.delenv("P1_NOPE", raising=False)

    assert expand_headers({"Authorization": "Bearer ${P1_KEY}", "X-Opt": "${P1_NOPE:-none}"}) == {
        "Authorization": "Bearer abc",
        "X-Opt": "none",
    }
    assert expand_env_mapping(
        {
            "SET": "${P1_KEY}",
            "MISSING": "${P1_NOPE}",
            "WITH_DEFAULT": "${P1_NOPE:-fallback}",
            "NUM": 42,
        }
    ) == {
        "SET": "abc",
        "MISSING": "${P1_NOPE}",
        "WITH_DEFAULT": "fallback",
        "NUM": 42,
    }


# ------------------------------------------------------------------ config_loader


def test_load_from_mcp_json_preserves_full_server_config(
    tmp_path, monkeypatch, capsys, fresh_registry
):
    monkeypatch.setenv("P1_API_KEY", "k-live")
    monkeypatch.delenv("P1_UNSET_KEY", raising=False)

    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "remote-http": {
                        "type": "http",
                        "url": "https://api.example.com/mcp",
                        "headers": {"Authorization": "Bearer ${P1_API_KEY}"},
                        "headersHelper": "echo '{}'",
                        "oauth": {"client_id": "cid-1", "scopes": "read write"},
                        "include_tools": ["search", "fetch"],
                        "exclude_tools": ["delete"],
                        "timeout": 45,
                    },
                    "legacy-sse": {
                        "type": "sse",
                        "url": "https://sse.example.com/events",
                        "headers": {"X-Env": "prod"},
                    },
                    "local-stdio": {
                        "command": "python",
                        "args": ["-m", "server"],
                        "env": {
                            "API_KEY": "${P1_API_KEY}",
                            "MODE": "${P1_UNSET_KEY:-readonly}",
                            "OPTIONAL": "${P1_UNSET_KEY}",
                        },
                        "include_tools": ["echo"],
                        "enabled": False,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "empty-home"))

    orig_exists = Path.exists

    def only_tmp_mcp_json(self: Path) -> bool:
        if self.name == "mcp.json" and self != mcp_file:
            return False
        return orig_exists(self)

    with patch.object(Path, "exists", only_tmp_mcp_json):
        loaded = config_loader._load_from_mcp_json(fresh_registry)

    assert loaded == 3
    assert capsys.readouterr().out == ""

    http_srv = fresh_registry.get_server("remote-http")
    assert http_srv is not None
    assert http_srv.transport == TransportType.HTTP
    assert http_srv.url == "https://api.example.com/mcp"
    assert http_srv.headers == {"Authorization": "Bearer ${P1_API_KEY}"}
    assert http_srv.headers_helper == "echo '{}'"
    assert http_srv.oauth == {"client_id": "cid-1", "scopes": "read write"}
    assert http_srv.include_tools == ["search", "fetch"]
    assert http_srv.exclude_tools == ["delete"]
    assert http_srv.timeout == 45

    sse_srv = fresh_registry.get_server("legacy-sse")
    assert sse_srv is not None
    assert sse_srv.transport == TransportType.SSE
    assert sse_srv.url == "https://sse.example.com/events"
    assert sse_srv.headers == {"X-Env": "prod"}

    stdio_srv = fresh_registry.get_server("local-stdio")
    assert stdio_srv is not None
    assert stdio_srv.transport == TransportType.STDIO
    assert stdio_srv.command == "python"
    assert stdio_srv.args == ["-m", "server"]
    assert stdio_srv.env == {
        "API_KEY": "k-live",
        "MODE": "readonly",
        "OPTIONAL": "${P1_UNSET_KEY}",
    }
    assert stdio_srv.include_tools == ["echo"]
    assert stdio_srv.enabled is False


def test_load_from_mcp_json_honors_joshu_home(tmp_path, monkeypatch, fresh_registry):
    custom_home = tmp_path / "custom_joshu_home"
    custom_home.mkdir()
    home_mcp = custom_home / "mcp.json"
    home_mcp.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "from-joshu-home": {
                        "type": "http",
                        "url": "https://home.example.com/mcp",
                        "headers": {"X-Source": "joshu-home"},
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("JOSHU_HOME", str(custom_home))
    empty_cwd = tmp_path / "empty_cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    orig_exists = Path.exists

    def skip_repo_mcp_json(self: Path) -> bool:
        if self.name == "mcp.json" and self != home_mcp:
            return False
        return orig_exists(self)

    with patch.object(Path, "exists", skip_repo_mcp_json):
        loaded = config_loader._load_from_mcp_json(fresh_registry)

    assert loaded == 1
    srv = fresh_registry.get_server("from-joshu-home")
    assert srv is not None
    assert srv.url == "https://home.example.com/mcp"
    assert srv.headers == {"X-Source": "joshu-home"}


def test_mcp_handler_reexports_config_loader_symbols():
    assert mcp_handler.load_mcp_servers_from_config is config_loader.load_mcp_servers_from_config
    assert mcp_handler._load_from_mcp_json is config_loader._load_from_mcp_json
    assert mcp_handler._expand_env_vars is config_loader._expand_env_vars
