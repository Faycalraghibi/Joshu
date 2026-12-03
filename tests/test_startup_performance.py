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

    def test_warm_up_in_background_warms_ssl_context(self, monkeypatch):
        from joshu.core import llm_client
        from joshu.ui.interactive import interactive_mode

        monkeypatch.setattr(llm_client, "_warm_ssl_context", None)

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


class TestBatch5NonBlockingMCP:
    def test_load_mcp_tools_wait_false_does_not_block_on_background_thread(self, monkeypatch):
        from joshu.mcp import startup

        startup.reset()
        gate = threading.Event()

        def slow_load():
            gate.wait(timeout=5.0)

        thread = threading.Thread(target=slow_load, daemon=True)
        monkeypatch.setattr(startup, "_loaded", False)
        monkeypatch.setattr(startup, "_background", thread)
        thread.start()
        try:
            assert startup.mcp_loading() is True
            assert startup.load_mcp_tools(wait=False) == 0
            # Must still be running — did not block on join()
            assert startup.mcp_loading() is True
        finally:
            gate.set()
            thread.join(timeout=2.0)
            startup.reset()

    def test_interactive_ensure_agent_does_not_wait_for_mcp(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        from joshu.ui.interactive.interactive_mode import InteractiveMode

        with patch("joshu.ui.interactive.interactive_mode.ContextProvider"):
            im = InteractiveMode("test-model", sandbox=False, verbose=False)

        fake_agent = MagicMock()
        fake_ui = MagicMock()
        with patch(
            "joshu.ui.agent_ui.create_console_agent", return_value=(fake_agent, fake_ui)
        ) as create_mock:
            assert im._ensure_agent() is True

        create_mock.assert_called_once()
        assert create_mock.call_args.kwargs.get("wait_for_mcp") is False

    def test_agent_sees_mcp_tools_registered_after_init(self, tmp_path, monkeypatch):
        from joshu.core.agent import Agent
        from joshu.core.llm_client import AssistantTurn
        from joshu.core.tool_registry import ToolRegistry, ToolSpec

        monkeypatch.chdir(tmp_path)

        class _DummyClient:
            model = "dummy"

            def complete(self, messages, tools=None, **kwargs):
                return AssistantTurn(content="ok")

        agent = Agent(client=_DummyClient(), cwd=tmp_path, persist=False)
        before = {t["function"]["name"] for t in agent.request_tools()}
        assert "mcp_late_tool" not in before

        ToolRegistry().register(
            ToolSpec(
                name="mcp_late_tool",
                description="Late MCP tool",
                parameters={"type": "object", "properties": {}},
                function=lambda: "ok",
                enabled=True,
                requires_approval=False,
            )
        )
        after = {t["function"]["name"] for t in agent.request_tools()}
        assert "mcp_late_tool" in after


class TestBatch5SSLWarmupAndHttpcore:
    def test_httpcore_in_warm_up_modules(self):
        from joshu.ui.interactive import interactive_mode

        assert "httpcore" in interactive_mode.WARM_UP_MODULES

    def test_warm_ssl_context_cached_and_passed_to_openai_client(self, monkeypatch):
        import ssl

        from joshu.core import llm_client

        monkeypatch.setattr(llm_client, "_warm_ssl_context", None)
        fake_ctx = ssl.create_default_context()
        with patch("ssl.create_default_context", return_value=fake_ctx) as mock_create:
            ctx1 = llm_client.warm_ssl_context()
            ctx2 = llm_client.warm_ssl_context()
            assert ctx1 is fake_ctx
            assert ctx2 is fake_ctx
            assert llm_client.get_warm_ssl_context() is fake_ctx
            mock_create.assert_called_once()

        with (
            patch("openai.DefaultHttpxClient") as mock_http_cls,
            patch("openai.OpenAI") as mock_openai,
        ):
            llm_client.OpenAIChatClient(base_url="https://example.test/v1", api_key="k", model="m")
            mock_http_cls.assert_called_once()
            assert mock_http_cls.call_args.kwargs.get("verify") is fake_ctx
            assert mock_openai.call_args.kwargs.get("http_client") is mock_http_cls.return_value

        # Fallback when DefaultHttpxClient rejects verify (e.g. httpx2 incompatibility)
        with (
            patch("openai.DefaultHttpxClient", side_effect=TypeError("unsupported")),
            patch("openai.OpenAI") as mock_openai,
        ):
            llm_client.OpenAIChatClient(base_url="https://example.test/v1", api_key="k", model="m")
            mock_openai.assert_called_once()
            assert "http_client" not in mock_openai.call_args.kwargs


class TestBatch5LazyCliAndContextProvider:
    def test_cli_import_does_not_eagerly_import_cli_handlers_or_context_provider(self):
        code = (
            "import sys\n"
            "import joshu.ui.cli\n"
            "assert 'joshu.ui.cli_handlers' not in sys.modules, 'cli_handlers eagerly imported'\n"
            "assert 'joshu.core.context_provider' not in sys.modules, 'context_provider eagerly imported'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_non_history_cli_command_skips_context_provider_and_system_info(self):
        from typer.testing import CliRunner

        from joshu.ui.cli import app

        with (
            patch("joshu.core.context_provider.ContextProvider") as mock_cp,
            patch("joshu.tools.system_info.get_detailed_system_info") as mock_sysinfo,
        ):
            result = CliRunner().invoke(app, ["config", "--get", "model"])

        assert result.exit_code == 0, result.output
        mock_cp.assert_not_called()
        mock_sysinfo.assert_not_called()

    def test_context_provider_defers_context_sessions_write_until_message_added(self, tmp_path):
        from joshu.core.context_provider import ContextProvider
        from joshu.core.storage import JsonFileStorage

        storage = JsonFileStorage(tmp_path / "data.json")
        provider = ContextProvider(
            storage_backend=storage,
            conversation_log_file=tmp_path / "log.json",
        )
        sessions_file = tmp_path / "context_sessions.json"
        assert not sessions_file.exists()

        # In-memory session still appears in list_sessions() without touching disk
        listed = [s["id"] for s in provider.list_sessions()]
        assert provider.session_id in listed
        assert not sessions_file.exists()

        # First message persists the session to context_sessions.json
        provider.add_to_history("user", "hello")
        assert sessions_file.exists()
        assert provider.session_id in [s["id"] for s in provider.list_sessions()]
