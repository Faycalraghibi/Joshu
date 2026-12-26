"""Phase 5 regression tests for legacy ContextProvider/MemoryStore quarantine,
dead CLI context plumbing cleanup, and shared presenters wiring in slash commands."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

from joshu.commands.types import ErrorActionReturn, MessageActionReturn
from joshu.core import context_provider as cp_mod
from joshu.core.memory import MemoryStore
from joshu.core.storage import EntryType, JsonFileStorage, QueryFilter, StorageEntry
from joshu.ui import cli, display
from joshu.ui.cli_handlers.commands import handle_history
from joshu.ui.cli_handlers.init import initialize_context


class TestDeadSymbolRemovalAndCliPlumbing:
    def test_dead_context_provider_symbols_removed(self):
        assert not hasattr(cp_mod, "ContextEntry")
        assert not hasattr(cp_mod.ContextProvider, "_load_conversation_history")

    def test_cli_history_does_not_instantiate_context_provider(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert hasattr(cli, "context_provider")

        with (
            patch("joshu.core.context_provider.ContextProvider") as mock_cp,
            patch("joshu.ui.cli.print_banner"),
        ):
            result = CliRunner().invoke(cli.app, ["history"])

        assert result.exit_code == 0, result.output
        mock_cp.assert_not_called()
        assert "No saved requests" in result.output

        # handle_history keeps backward-compatible optional context_provider parameter
        handle_history(5, context_provider=None)
        handle_history(5)

    def test_initialize_context_never_constructs_context_provider(self):
        with (
            patch("joshu.core.context_provider.ContextProvider") as mock_cp,
            patch("joshu.tools.system_info.get_detailed_system_info") as mock_sysinfo,
        ):
            cfg1, cp1, _ = initialize_context()
            cfg2, cp2, _ = initialize_context(with_context=True)

        assert cfg1 is not None and cfg2 is not None
        assert cp1 is None and cp2 is None
        mock_cp.assert_not_called()
        mock_sysinfo.assert_not_called()


class TestMemoryStoreDeduplication:
    def test_set_replaces_existing_entry_without_accumulating_duplicates(self, tmp_path):
        storage = JsonFileStorage(tmp_path / "data.json")
        store = MemoryStore(storage_backend=storage)

        store.set("theme", "dark")
        store.set("theme", "light")
        store.set("theme", "plain")
        store.set("lang", "python")

        rows = storage.query_entries(QueryFilter(entry_type=EntryType.MEMORY))
        theme_rows = [r for r in rows if r.data.get("key") == "theme"]
        lang_rows = [r for r in rows if r.data.get("key") == "lang"]

        assert len(theme_rows) == 1
        assert theme_rows[0].data["value"] == "plain"
        assert len(lang_rows) == 1
        assert lang_rows[0].data["value"] == "python"

        reloaded = MemoryStore(storage_backend=JsonFileStorage(tmp_path / "data.json"))
        assert reloaded.get("theme") == "plain"
        assert reloaded.get("lang") == "python"

    def test_prunes_legacy_duplicate_rows_on_load_set_and_delete(self, tmp_path):
        path = tmp_path / "legacy_data.json"
        storage = JsonFileStorage(path)
        storage.save_entry(
            StorageEntry(
                id="old-1",
                type=EntryType.MEMORY,
                data={"key": "pref", "value": "v1"},
                timestamp=100.0,
                metadata={"key": "pref"},
            )
        )
        storage.save_entry(
            StorageEntry(
                id="old-2",
                type=EntryType.MEMORY,
                data={"key": "pref", "value": "v2"},
                timestamp=200.0,
                metadata={"key": "pref"},
            )
        )
        storage.save_entry(
            StorageEntry(
                id="old-3",
                type=EntryType.MEMORY,
                data={"key": "pref", "value": "v3"},
                timestamp=300.0,
                metadata={"key": "pref"},
            )
        )

        store = MemoryStore(storage_backend=storage)
        # Newest entry wins on cache load
        assert store.get("pref") == "v3"

        # Updating collapses all 3 legacy rows into 1
        store.set("pref", "v4")
        remaining = storage.query_entries(QueryFilter(entry_type=EntryType.MEMORY))
        assert len(remaining) == 1
        assert remaining[0].data["value"] == "v4"

        # Add another duplicate manually and confirm delete removes all rows for the key
        storage.save_entry(
            StorageEntry(
                id="dup-extra",
                type=EntryType.MEMORY,
                data={"key": "pref", "value": "stale"},
                timestamp=50.0,
                metadata={"key": "pref"},
            )
        )
        assert store.delete("pref") is True
        assert storage.query_entries(QueryFilter(entry_type=EntryType.MEMORY)) == []
        assert store.get("pref") is None


class TestLazyContextProviderQuarantine:
    def test_default_agent_mode_never_instantiates_context_provider_or_writes_data_json(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("prompt_toolkit")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "joshu_home"))

        from joshu.ui.interactive.interactive_mode import InteractiveMode

        with patch("joshu.ui.interactive.interactive_mode.ContextProvider") as mock_cp:
            mode = InteractiveMode("test-model", sandbox=False, verbose=False)
            assert mode._context_provider is None
            mock_cp.assert_not_called()

            fake_agent = MagicMock()
            fake_agent.permissions.mode = None
            fake_agent.messages = []
            fake_agent.context_window = 128000
            fake_agent.run.return_value = SimpleNamespace(text="Agent reply", metadata={})
            fake_ui = MagicMock()
            fake_ui.todo_progress = None

            mode.agent = fake_agent
            mode.agent_ui = fake_ui

            with patch("joshu.ui.key_listener.KeyListener") as mock_kl:
                mock_kl.return_value.__enter__.return_value = MagicMock(typed="")
                mock_kl.return_value.__exit__.return_value = False
                assert mode._handle_user_input("hello agent") is True

            assert mode._context_provider is None
            mock_cp.assert_not_called()
            assert not (tmp_path / "joshu_home" / "data.json").exists()

    def test_context_provider_activates_on_property_access_and_supports_setter(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("prompt_toolkit")
        monkeypatch.chdir(tmp_path)

        from joshu.ui.interactive.interactive_mode import InteractiveMode

        fake_cp = MagicMock()
        with patch(
            "joshu.ui.interactive.interactive_mode.ContextProvider", return_value=fake_cp
        ) as mock_cp:
            mode = InteractiveMode("test-model", sandbox=False, verbose=False)
            mock_cp.assert_not_called()

            # Property access lazily instantiates and caches ContextProvider
            assert mode.context_provider is fake_cp
            assert mode.context_provider is fake_cp
            mock_cp.assert_called_once()

        # Setter updates both InteractiveMode and CommandHandler delegation
        replacement = MagicMock()
        mode.context_provider = replacement
        assert mode.context_provider is replacement
        assert mode.command_handler.context_provider is replacement

    def test_context_provider_activates_in_ask_mode(self, tmp_path, monkeypatch):
        pytest.importorskip("prompt_toolkit")
        monkeypatch.chdir(tmp_path)

        from joshu.core.llm_client import AssistantTurn
        from joshu.ui.interactive.interactive_mode import InteractiveMode

        fake_cp = MagicMock()
        fake_cp.get_relevant_context.return_value = []
        fake_client = MagicMock(model="test-model")
        fake_client.complete.return_value = AssistantTurn(content="Direct answer")

        with (
            patch(
                "joshu.ui.interactive.interactive_mode.ContextProvider", return_value=fake_cp
            ) as mock_cp,
            patch("joshu.core.llm_client.create_chat_client", return_value=fake_client),
        ):
            mode = InteractiveMode("test-model", sandbox=False, verbose=False)
            mode._show_message = MagicMock()

            assert mode._handle_user_input("/ask") is True
            assert mode.interaction_mode == "ask"
            mock_cp.assert_not_called()

            assert mode._handle_user_input("what is python?") is True
            mock_cp.assert_called_once()
            roles = [call.args[0] for call in fake_cp.add_to_history.call_args_list]
            assert roles == ["user", "assistant"]

    def test_auto_memory_does_not_activate_context_provider_but_semantic_status_does(
        self, tmp_path, monkeypatch
    ):
        pytest.importorskip("prompt_toolkit")
        monkeypatch.chdir(tmp_path)

        from joshu.ui.interactive.interactive_mode import InteractiveMode

        fake_cp = MagicMock()
        fake_cp.semantic_memory.enabled = False

        with patch(
            "joshu.ui.interactive.interactive_mode.ContextProvider", return_value=fake_cp
        ) as mock_cp:
            mode = InteractiveMode("test-model", sandbox=False, verbose=False)
            mode._show_message = MagicMock()

            assert mode.command_handler.handle_slash_command("/memory") is True
            mock_cp.assert_not_called()

            assert mode.command_handler.handle_slash_command("/memory status") is True
            mock_cp.assert_called_once()


class TestSharedPresentersInSlashCommands:
    @pytest.fixture
    def screen(self):
        buffer = io.StringIO()
        original = display.console
        display.console = Console(file=buffer, width=140, color_system=None)
        yield buffer
        display.console = original

    @pytest.fixture
    def mode(self, tmp_path, monkeypatch, screen):
        pytest.importorskip("prompt_toolkit")
        monkeypatch.chdir(tmp_path)
        from joshu.ui.interactive.interactive_mode import InteractiveMode

        instance = InteractiveMode("test-model", sandbox=False, verbose=False)
        instance._show_message = MagicMock()
        instance.config_manager.save_config = MagicMock()
        return instance

    def test_slash_status_delegates_to_render_status(self, mode):
        with patch("joshu.ui.presenters.render_status") as mock_render:
            assert mode.command_handler.handle_slash_command("/status") is True

        mock_render.assert_called_once()
        kwargs = mock_render.call_args.kwargs
        assert kwargs["config"] is mode.config_manager
        assert kwargs["model"] == "test-model"
        assert kwargs["session_id"] == "not started"
        assert "mcp_count" in kwargs and "skills_count" in kwargs

    def test_slash_doctor_delegates_to_render_doctor(self, mode):
        with patch("joshu.ui.presenters.render_doctor") as mock_render:
            assert mode.command_handler.handle_slash_command("/doctor") is True
            assert mode.command_handler.handle_slash_command("/doctor --offline") is True

        assert mock_render.call_count == 2
        assert mock_render.call_args_list[0].kwargs["offline"] is False
        assert mock_render.call_args_list[1].kwargs["offline"] is True
        assert mock_render.call_args_list[1].kwargs["config"] is mode.config_manager

    def test_slash_config_uses_coerce_config_value(self, mode):
        mode.config_manager.set = MagicMock(return_value=True)
        # Version-like strings ("1.2.3") must stay str instead of raising ValueError
        assert mode.command_handler.handle_slash_command("/config model 1.2.3") is True
        mode.config_manager.set.assert_called_with("model", "1.2.3")

        assert mode.command_handler.handle_slash_command("/config vim_mode true") is True
        mode.config_manager.set.assert_called_with("vim_mode", True)

    def test_slash_ide_delegates_to_print_ide_result(self, mode, screen):
        msg = MessageActionReturn(message="IDE connected", message_type="info")
        err = ErrorActionReturn(error_message="IDE error", error_code="ERR")

        with (
            patch("joshu.commands.ide.handle_ide_command", side_effect=[msg, err]),
            patch(
                "joshu.ui.presenters.print_ide_result",
                wraps=__import__(
                    "joshu.ui.presenters", fromlist=["print_ide_result"]
                ).print_ide_result,
            ) as spy_print,
        ):
            assert mode.command_handler.handle_slash_command("/ide status") is True
            assert mode.command_handler.handle_slash_command("/ide status") is True

        assert spy_print.call_count == 2
        assert all(c.kwargs.get("exit_on_error") is False for c in spy_print.call_args_list)
        out = screen.getvalue()
        assert "IDE connected" in out and "IDE error" in out

    def test_slash_sandbox_uses_check_line(self, mode, screen):
        with patch(
            "joshu.ui.presenters.check_line",
            wraps=__import__("joshu.ui.presenters", fromlist=["check_line"]).check_line,
        ) as spy_check:
            assert mode.command_handler.handle_slash_command("/sandbox") is True

        assert spy_check.call_count == 3
        assert "Shell sandbox:" in screen.getvalue()

    def test_run_agent_delegates_to_prepare_prompt_inputs(self, mode, tmp_path):
        note = tmp_path / "notes.txt"
        note.write_text("important details", encoding="utf-8")

        fake_agent = MagicMock()
        fake_agent.permissions.mode = None
        fake_agent.messages = []
        fake_agent.context_window = 128000
        fake_agent.run.return_value = SimpleNamespace(text="done", metadata={})
        fake_ui = MagicMock()
        fake_ui.todo_progress = None
        mode.agent = fake_agent
        mode.agent_ui = fake_ui

        with (
            patch(
                "joshu.ui.presenters.prepare_prompt_inputs",
                wraps=__import__(
                    "joshu.ui.presenters", fromlist=["prepare_prompt_inputs"]
                ).prepare_prompt_inputs,
            ) as spy_prepare,
            patch("joshu.ui.key_listener.KeyListener") as mock_kl,
        ):
            mock_kl.return_value.__enter__.return_value = MagicMock(typed="")
            mock_kl.return_value.__exit__.return_value = False
            assert mode._run_agent("read @notes.txt") is True

        spy_prepare.assert_called_once_with("read @notes.txt")
        sent_prompt = fake_agent.run.call_args.args[0]
        assert "important details" in sent_prompt
        mode._show_message.assert_any_call("Attached: notes.txt")
