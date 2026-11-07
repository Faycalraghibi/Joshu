"""Tests for startup and MCP initialization performance fixes (Batch 1)."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from joshu import __version__
from joshu.mcp.discovery import discover_mcp_tools
from joshu.mcp.registry import MCPServerRegistry
from joshu.mcp.schemas import MCPServerConfig, MCPToolDefinition, TransportType


@pytest.fixture
def reset_mcp_registry():
    MCPServerRegistry._instance = None
    yield
    MCPServerRegistry._instance = None


class TestMCPStartupOptimizations:
    def test_discover_mcp_tools_skips_unresolved_env_vars(self, reset_mcp_registry):
        registry = MCPServerRegistry()
        registry.add_server(
            MCPServerConfig(
                name="unconfigured_env",
                transport=TransportType.STDIO,
                command="npx",
                args=["some-server"],
                env={"API_KEY": "${MISSING_API_KEY}"},
                enabled=True,
            )
        )
        registry.add_server(
            MCPServerConfig(
                name="unconfigured_url",
                transport=TransportType.HTTP,
                url="https://example.com/${MISSING_PATH}",
                enabled=True,
            )
        )
        registry.add_server(
            MCPServerConfig(
                name="configured",
                transport=TransportType.STDIO,
                command="echo",
                env={"API_KEY": "real-key"},
                enabled=True,
            )
        )

        mock_transport = MagicMock()
        mock_transport.list_tools = AsyncMock(
            return_value=[
                MCPToolDefinition(name="ping", description="Ping", server_name="configured")
            ]
        )

        connected: list[str] = []

        async def fake_connect(name: str) -> bool:
            connected.append(name)
            registry._transports[name] = mock_transport
            return True

        with patch.object(registry, "connect_server", side_effect=fake_connect):
            tools = asyncio.run(discover_mcp_tools(registry))

        assert connected == ["configured"]
        assert [t.name for t in tools] == ["ping"]

    def test_discover_mcp_tools_connects_servers_in_parallel(self, reset_mcp_registry):
        registry = MCPServerRegistry()
        for name in ("srv_a", "srv_b"):
            registry.add_server(
                MCPServerConfig(
                    name=name,
                    transport=TransportType.STDIO,
                    command="echo",
                    enabled=True,
                )
            )

        async def run_discovery():
            started = {"srv_a": asyncio.Event(), "srv_b": asyncio.Event()}
            transports = {}
            for name in ("srv_a", "srv_b"):
                t = MagicMock()
                t.list_tools = AsyncMock(
                    return_value=[
                        MCPToolDefinition(name=f"{name}_tool", description="Tool", server_name=name)
                    ]
                )
                transports[name] = t

            async def barrier_connect(name: str) -> bool:
                started[name].set()
                other = "srv_b" if name == "srv_a" else "srv_a"
                # Only succeeds if both servers connect concurrently
                await asyncio.wait_for(started[other].wait(), timeout=0.5)
                registry._transports[name] = transports[name]
                return True

            with patch.object(registry, "connect_server", side_effect=barrier_connect):
                return await discover_mcp_tools(registry)

        tools = asyncio.run(run_discovery())
        assert [t.name for t in tools] == ["srv_a_tool", "srv_b_tool"]

    def test_init_prompt_toolkit_does_not_import_mcp_when_unloaded(self, tmp_path):
        code = (
            "import sys\n"
            "from unittest.mock import patch\n"
            "from joshu.ui.interactive.interactive_mode import InteractiveMode\n"
            "with patch('joshu.ui.interactive.interactive_mode.ContextProvider'):\n"
            "    InteractiveMode('test-model', sandbox=False, verbose=False)\n"
            "assert 'joshu.mcp' not in sys.modules, 'joshu.mcp was eagerly imported'\n"
            "assert 'httpx' not in sys.modules, 'httpx was eagerly imported'\n"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr


class TestLazyBs4AndWarmup:
    def test_web_fetch_import_does_not_eagerly_import_bs4(self):
        code = (
            "import sys\n"
            "import joshu.tools.web_fetch as wf\n"
            "assert 'bs4' not in sys.modules, 'bs4 was eagerly imported at module load'\n"
            "out = wf.html_to_markdown('<html><body><h1>Title</h1><p>Body</p></body></html>')\n"
            "assert '# Title' in out and 'Body' in out\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_warm_up_in_background_warms_ssl_context(self):
        from joshu.ui.interactive import interactive_mode

        started: list[threading.Thread] = []
        real_thread = threading.Thread

        def capture_thread(*args, **kwargs):
            t = real_thread(*args, **kwargs)
            started.append(t)
            return t

        with (
            patch("threading.Thread", side_effect=capture_thread),
            patch("ssl.create_default_context") as mock_ssl,
            patch("importlib.import_module"),
        ):
            interactive_mode.warm_up_in_background()
            assert len(started) == 1
            started[0].join(timeout=5.0)

        mock_ssl.assert_called_once()


class TestCliVersionFastPath:
    def test_cli_version_output_and_exit_code(self):
        for flag in ("--version", "-v"):
            proc = subprocess.run(
                [sys.executable, "-m", "joshu.ui.cli", flag],
                capture_output=True,
                text=True,
            )
            assert proc.returncode == 0, proc.stderr
            assert proc.stdout.strip() == f"Joshu v{__version__}"

    def test_cli_version_fast_path_skips_typer_and_rich(self):
        code = (
            "import sys\n"
            "sys.argv = ['joshu', '--version']\n"
            "try:\n"
            "    import joshu.ui.cli\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0\n"
            "else:\n"
            "    raise AssertionError('Expected SystemExit(0) from version fast-path')\n"
            "assert 'typer' not in sys.modules, 'typer was imported on --version fast-path'\n"
            "assert 'rich' not in sys.modules, 'rich was imported on --version fast-path'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == f"Joshu v{__version__}"
