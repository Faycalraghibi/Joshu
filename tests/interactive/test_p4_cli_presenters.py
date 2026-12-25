"""Phase 4 regression tests for presenters.py, cli_run.py, cli_ide.py, and cli.py extraction."""

from __future__ import annotations

import base64
import io
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import typer
from rich.console import Console
from typer.testing import CliRunner

from joshu import __version__
from joshu.commands.types import ErrorActionReturn, MessageActionReturn
from joshu.core.images import ImageError
from joshu.core.model_catalog import CheckResult
from joshu.ui import cli, cli_ide, cli_run
from joshu.ui.presenters import (
    PromptInputs,
    check_line,
    coerce_config_value,
    prepare_prompt_inputs,
    print_ide_result,
    render_doctor,
    render_status,
)

PNG_1X1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNgYGD4DwABBAEAwS2OUAAAAABJRU5ErkJggg=="
)


class TestCoerceConfigValue:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("true", True),
            ("TRUE", True),
            ("false", False),
            ("False", False),
            ("0", 0),
            ("256", 256),
            ("0.5", 0.5),
            ("3.14", 3.14),
            ("1.2.3", "1.2.3"),
            ("1.2.3.4", "1.2.3.4"),
            (".", "."),
            ("²", "²"),
            ("gpt-4.1", "gpt-4.1"),
            ("", ""),
        ],
    )
    def test_coerces_safely(self, raw, expected):
        actual = coerce_config_value(raw)
        assert actual == expected
        assert type(actual) is type(expected)


class TestPreparePromptInputs:
    def test_combines_explicit_images_inline_images_and_file_refs(self, tmp_path):
        img_explicit = tmp_path / "explicit.jpg"
        img_inline = tmp_path / "inline.png"
        note = tmp_path / "notes.txt"
        img_explicit.write_bytes(PNG_1X1)
        img_inline.write_bytes(PNG_1X1)
        note.write_text("hello world", encoding="utf-8")

        prepared = prepare_prompt_inputs(
            "check @inline.png and @notes.txt",
            images=[str(img_explicit)],
            cwd=tmp_path,
            validate_images=True,
        )

        assert isinstance(prepared, PromptInputs)
        assert "[image: inline.png]" in prepared.prompt
        assert "hello world" in prepared.prompt
        assert prepared.images == [img_explicit, img_inline]
        assert prepared.files == ["notes.txt"]

    def test_validate_images_raises_on_missing_file(self, tmp_path):
        with pytest.raises(ImageError, match="Image not found"):
            prepare_prompt_inputs(
                "describe this",
                images=[str(tmp_path / "missing.png")],
                cwd=tmp_path,
                validate_images=True,
            )


class TestPresenterRendering:
    def test_check_line_marks_and_detail(self):
        ok_text = check_line(True, "Python 3.13", "ready").plain
        fail_text = check_line(False, "API key", "missing").plain
        warn_text = check_line(None, "rg", "not found").plain

        assert "✓" in ok_text and "Python 3.13" in ok_text and "ready" in ok_text
        assert "✗" in fail_text and "API key" in fail_text and "missing" in fail_text
        assert "!" in warn_text and "rg" in warn_text and "not found" in warn_text

    def test_render_status_basic_and_interactive_fields(self, tmp_path):
        buf = io.StringIO()
        rec = Console(file=buf, width=120, color_system=None)
        fake_cfg = MagicMock()
        fake_cfg.get.side_effect = lambda key, default=None: {
            "provider": "openai",
            "model": "gpt-4o",
            "permission_mode": "accept_edits",
        }.get(key, default)
        fake_cfg.layers = [("user", tmp_path / "config.yaml")]

        render_status(
            rec,
            config=fake_cfg,
            cwd=tmp_path,
            directory=str(tmp_path),
            session_id="sess-123",
            skills_count=3,
            mcp_count=2,
        )

        text = buf.getvalue()
        assert f"Joshu v{__version__}" in text
        assert "openai" in text
        assert "gpt-4o" in text
        assert "accept edits" in text
        assert "sess-123" in text
        assert "MCP servers" in text

    def test_render_doctor_offline_skips_live_model_check(self):
        buf = io.StringIO()
        rec = Console(file=buf, width=120, color_system=None)
        fake_cfg = MagicMock()
        fake_cfg.get.side_effect = lambda key, default=None: {
            "provider": "ollama",
            "model": "llama3",
            "providers": {},
        }.get(key, default)
        fake_cfg.layers = []
        fake_cfg.untrusted_project_config = None

        with patch("joshu.core.model_catalog.check_model") as mock_check:
            render_doctor(rec, offline=True, config=fake_cfg)

        mock_check.assert_not_called()
        out = buf.getvalue()
        assert "Python" in out
        assert "Provider ollama" in out

    def test_render_doctor_online_reports_model_check(self, monkeypatch):
        buf = io.StringIO()
        rec = Console(file=buf, width=120, color_system=None)
        monkeypatch.setenv("NVIDIA_API_KEY", "test-key")
        fake_cfg = MagicMock()
        fake_cfg.get.side_effect = lambda key, default=None: {
            "provider": "nvidia",
            "model": "nvidia/demo",
            "providers": {},
        }.get(key, default)
        fake_cfg.layers = []
        fake_cfg.untrusted_project_config = None

        with patch(
            "joshu.core.model_catalog.check_model",
            return_value=CheckResult(ok=True, tool_call=True, seconds=0.4),
        ):
            render_doctor(rec, offline=False, config=fake_cfg)

        out = buf.getvalue()
        assert "✓ Model nvidia/demo" in out
        assert "answers and calls tools" in out

    def test_print_ide_result_message_and_error(self):
        buf = io.StringIO()
        rec = Console(file=buf, width=120, color_system=None)

        ok = print_ide_result(rec, MessageActionReturn(message="IDE ready", message_type="info"))
        assert ok is True
        assert "IDE ready" in buf.getvalue()

        err = ErrorActionReturn(error_message="IDE failed", error_code="ERR")
        assert print_ide_result(rec, err, exit_on_error=False) is False
        assert "IDE failed" in buf.getvalue()

        with pytest.raises(typer.Exit) as exc_info:
            print_ide_result(rec, err, exit_on_error=True)
        assert exc_info.value.exit_code == 1


class TestCliExtractionAndPatchTargets:
    def test_ide_app_reexported_and_registered(self):
        assert cli.ide_app is cli_ide.ide_app
        assert "ide" in cli.subcommand_names()

    def test_cli_patch_targets_honored_by_run_command(self):
        runner = CliRunner()
        setup_logging = MagicMock()

        def fake_get_handler(name: str):
            if name == "initialize_context":
                return lambda with_context=False: (MagicMock(), None, "demo-model")
            if name == "setup_logging":
                return setup_logging
            raise AssertionError(f"Unexpected handler lookup: {name}")

        with (
            patch("joshu.ui.cli.execute_agent_prompt", return_value=0) as mock_exec,
            patch("joshu.ui.cli._get_handler", side_effect=fake_get_handler),
        ):
            result = runner.invoke(cli.app, ["run", "-p", "hello"])
        assert result.exit_code == 0, result.output
        mock_exec.assert_called_once()
        assert mock_exec.call_args.args[0] == "hello"
        setup_logging.assert_called_once_with(False)

    def test_cli_stream_json_patch_target_honored(self):
        runner = CliRunner()
        setup_logging = MagicMock()

        def fake_get_handler(name: str):
            if name == "initialize_context":
                return lambda with_context=False: (MagicMock(), None, "demo-model")
            if name == "setup_logging":
                return setup_logging
            raise AssertionError(f"Unexpected handler lookup: {name}")

        with (
            patch("joshu.ui.cli.run_stream_json", return_value=0) as mock_stream,
            patch("joshu.ui.cli._get_handler", side_effect=fake_get_handler),
        ):
            result = runner.invoke(cli.app, ["run", "--output-format", "stream-json", "hi"])
        assert result.exit_code == 0, result.output
        mock_stream.assert_called_once()
        setup_logging.assert_called_once_with(False)

    def test_json_mode_errors_keep_stdout_pure(self, capsys):
        code = cli_run.execute_agent_prompt(
            "hi",
            model=None,
            permission_mode="not_a_real_mode",
            headless=True,
            output_format="json",
            sandbox=False,
        )
        captured = capsys.readouterr()
        assert code == 2
        assert captured.out == ""
        assert "not_a_real_mode" in captured.err

    def test_run_json_mode_missing_prompt_and_bad_effort_keep_stdout_pure(self, capsys):
        with pytest.raises(typer.Exit) as exc_effort:
            cli_run.run_command(
                prompt="hi",
                interactive=False,
                yes=False,
                model=None,
                sandbox=False,
                verbose=False,
                permission_mode=None,
                print_mode=True,
                output_format="json",
                input_format="text",
                provider=None,
                resume=None,
                continue_last=False,
                image=None,
                max_budget_usd=None,
                max_request_tokens=None,
                effort="not-valid",
                output_schema=None,
                background=False,
                system_prompt=None,
                append_system_prompt=None,
                allowed_tools=None,
                disallowed_tools=None,
                add_dir=None,
                max_turns=None,
                mcp_config=None,
                settings=None,
                session_id=None,
                fork_session=False,
                console=Console(),
                current_model=None,
                print_banner_fn=lambda m: None,
                start_interactive_fn=lambda *a: None,
                get_handler_fn=lambda name: lambda *a: None,
                run_stream_json_fn=lambda *a, **kw: 0,
                execute_agent_prompt_fn=lambda *a, **kw: 0,
            )
        captured = capsys.readouterr()
        assert exc_effort.value.exit_code == 2
        assert captured.out == ""
        assert "Unknown effort" in captured.err

        with pytest.raises(typer.Exit) as exc_prompt:
            cli_run.run_command(
                prompt=None,
                interactive=False,
                yes=False,
                model=None,
                sandbox=False,
                verbose=False,
                permission_mode=None,
                print_mode=True,
                output_format="json",
                input_format="text",
                provider=None,
                resume=None,
                continue_last=False,
                image=None,
                max_budget_usd=None,
                max_request_tokens=None,
                effort=None,
                output_schema=None,
                background=False,
                system_prompt=None,
                append_system_prompt=None,
                allowed_tools=None,
                disallowed_tools=None,
                add_dir=None,
                max_turns=None,
                mcp_config=None,
                settings=None,
                session_id=None,
                fork_session=False,
                console=Console(),
                current_model=None,
                print_banner_fn=lambda m: None,
                start_interactive_fn=lambda *a: None,
                get_handler_fn=lambda name: lambda *a: None,
                run_stream_json_fn=lambda *a, **kw: 0,
                execute_agent_prompt_fn=lambda *a, **kw: 0,
            )
        captured2 = capsys.readouterr()
        assert exc_prompt.value.exit_code == 1
        assert captured2.out == ""
        assert "Prompt is required" in captured2.err

    def test_ide_serve_runs_cleanly_via_asyncio_run(self):
        fake_server = SimpleNamespace(
            config=SimpleNamespace(workspace_path="", host="", port=0),
            start=AsyncMock(return_value=45678),
            stop=AsyncMock(),
        )
        with (
            patch("joshu.ide.server.get_ide_server", return_value=fake_server),
            patch("threading.Event.wait", side_effect=KeyboardInterrupt),
        ):
            result = CliRunner().invoke(
                cli.app, ["ide", "serve", "--host", "127.0.0.1", "--port", "45678"]
            )
        assert result.exit_code == 0, result.output
        assert "45678" in result.output
        fake_server.start.assert_awaited_once()
        fake_server.stop.assert_awaited_once()


class TestLazyImportAndStartupInvariants:
    def test_import_presenters_is_lazy(self):
        code = (
            "import sys\n"
            "import joshu.ui.presenters\n"
            "for mod in ('typer', 'rich', 'joshu.core.context_provider', 'joshu.mcp', 'joshu.ide'):\n"
            "    assert mod not in sys.modules, f'{mod} eagerly imported by presenters'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_import_cli_keeps_handlers_context_ide_and_mcp_lazy(self):
        code = (
            "import sys\n"
            "import joshu.ui.cli\n"
            "for mod in (\n"
            "    'joshu.ui.cli_handlers',\n"
            "    'joshu.core.context_provider',\n"
            "    'joshu.ide',\n"
            "    'joshu.commands.ide',\n"
            "    'joshu.mcp',\n"
            "):\n"
            "    assert mod not in sys.modules, f'{mod} eagerly imported by cli'\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr

    def test_version_fast_path_skips_typer_and_rich(self):
        code = (
            "import sys\n"
            "sys.argv = ['joshu', '-v']\n"
            "try:\n"
            "    import joshu.ui.cli\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0\n"
            "else:\n"
            "    raise AssertionError('Expected SystemExit(0)')\n"
            "assert 'typer' not in sys.modules\n"
            "assert 'rich' not in sys.modules\n"
        )
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == f"Joshu v{__version__}"
