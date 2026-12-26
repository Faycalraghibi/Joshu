"""Phase 5 cleanup tests: core/extensions decoupling, subdir discovery, and agents pruning."""

from __future__ import annotations

import ast
from pathlib import Path

from joshu.core.custom_commands import command_dirs, discover_commands
from joshu.core.output_styles import available_styles, style_dirs, style_instructions
from joshu.core.toml_commands import (
    PLACEHOLDER_PATTERN,
    TOMLCommand,
    parse_toml_command,
)

REPO_SRC = Path(__file__).resolve().parents[2] / "src" / "joshu"


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _imported_modules(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                modules.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


class TestCoreExtensionsDecoupling:
    """`joshu.core` must not import from `joshu.extensions`."""

    def test_custom_commands_has_no_extensions_import(self) -> None:
        modules = _imported_modules(REPO_SRC / "core" / "custom_commands.py")
        assert not any(
            m == "joshu.extensions" or m.startswith("joshu.extensions.") for m in modules
        )

    def test_no_core_module_imports_extensions(self) -> None:
        offenders: list[str] = []
        for py_file in (REPO_SRC / "core").rglob("*.py"):
            modules = _imported_modules(py_file)
            if any(m == "joshu.extensions" or m.startswith("joshu.extensions.") for m in modules):
                offenders.append(str(py_file))
        assert offenders == []

    def test_extensions_delegates_to_core_toml_commands(self) -> None:
        import joshu.extensions as extensions_pkg
        import joshu.extensions.commands as ext_commands

        assert ext_commands.PLACEHOLDER_PATTERN is PLACEHOLDER_PATTERN
        assert ext_commands.TOMLCommand is TOMLCommand
        assert ext_commands.parse_toml_command is parse_toml_command
        assert not hasattr(TOMLCommand, "execute_shell")
        for dead in (
            "TOMLCommandRegistry",
            "get_toml_command_registry",
            "get_prefixed_command_name",
        ):
            assert not hasattr(ext_commands, dead)
            assert not hasattr(extensions_pkg, dead)


class TestParseTomlCommand:
    """Behavior of `joshu.core.toml_commands`."""

    def test_parse_command_section(self, tmp_path: Path) -> None:
        toml_file = _write(
            tmp_path / "deploy.toml",
            '[command]\ndescription = "Deploy app"\nprompt = "Deploy {{args}}"\nshell = "echo ok"\n',
        )
        cmd = parse_toml_command(toml_file, extension_name="ops")
        assert cmd is not None
        assert cmd.name == "deploy"
        assert cmd.description == "Deploy app"
        assert cmd.prompt == "Deploy {{args}}"
        assert cmd.shell == "echo ok"
        assert cmd.extension_name == "ops"
        assert cmd.file_path == toml_file

    def test_parse_top_level_keys(self, tmp_path: Path) -> None:
        toml_file = _write(
            tmp_path / "status.toml",
            'description = "Status"\nprompt = "Check {{args}}"\n',
        )
        cmd = parse_toml_command(toml_file)
        assert cmd is not None
        assert cmd.name == "status"
        assert cmd.description == "Status"
        assert cmd.build_prompt(args="prod") == "Check prod"

    def test_parse_invalid_and_missing_toml_returns_none(self, tmp_path: Path) -> None:
        bad = _write(tmp_path / "broken.toml", "prompt = [unterminated")
        assert parse_toml_command(bad) is None
        assert parse_toml_command(tmp_path / "missing.toml") is None

    def test_build_prompt_does_not_mutate_values_dict(self) -> None:
        cmd = TOMLCommand(name="hi", prompt="Hello {{user}}: {{args}}")
        values = {"user": "Ada"}
        assert cmd.build_prompt(args="ship it", values=values) == "Hello Ada: ship it"
        assert values == {"user": "Ada"}


class TestSubdirectoryDiscovery:
    """`custom_commands` and `output_styles` scan repo root + cwd like `skills`."""

    def test_custom_commands_discovered_from_nested_subdir(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        subdir = repo / "packages" / "api"
        subdir.mkdir(parents=True)

        _write(repo / ".joshu" / "commands" / "root_only.md", "From repo root")
        _write(repo / ".joshu" / "commands" / "shared.md", "Repo version")
        _write(subdir / ".joshu" / "commands" / "shared.md", "Subdir version")
        _write(repo / ".claude" / "commands" / "claude_root.md", "Claude repo command")

        commands = discover_commands(subdir)
        assert commands["root_only"].prompt == "From repo root"
        assert commands["shared"].prompt == "Subdir version"
        assert commands["claude_root"].prompt == "Claude repo command"

    def test_custom_commands_dirs_deduplicated_at_repo_root(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)

        dirs = command_dirs(repo)
        resolved = [d.resolve() for d in dirs]
        assert resolved.count((repo / ".joshu" / "commands").resolve()) == 1

    def test_output_styles_discovered_from_nested_subdir(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)
        subdir = repo / "packages" / "web"
        subdir.mkdir(parents=True)

        _write(
            repo / ".joshu" / "output-styles" / "root_style.md",
            "description: Root style\nUse bullet points.",
        )
        _write(
            repo / ".joshu" / "output-styles" / "shared.md",
            "description: Repo shared\nRepo instructions.",
        )
        _write(
            subdir / ".joshu" / "output-styles" / "shared.md",
            "description: Subdir shared\nSubdir instructions.",
        )

        styles = available_styles(subdir)
        assert styles["root_style"].description == "Root style"
        assert style_instructions("root_style", subdir) == "Use bullet points."
        assert styles["shared"].description == "Subdir shared"
        assert style_instructions("shared", subdir) == "Subdir instructions."

    def test_output_styles_dirs_deduplicated_at_repo_root(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        (repo / ".git").mkdir(parents=True)

        dirs = style_dirs(repo)
        resolved = [d.resolve() for d in dirs]
        assert resolved.count((repo / ".joshu" / "output-styles").resolve()) == 1


class TestAgentsCleanImports:
    """`joshu.agents` exports only live definitions, loaders, and exceptions."""

    def test_agents_exports_are_clean_and_valid(self) -> None:
        import joshu.agents as agents_pkg
        import joshu.agents.definitions as agents_defs
        import joshu.agents.exceptions as agents_exc

        for name in agents_pkg.__all__:
            assert hasattr(agents_pkg, name), f"Missing exported symbol: {name}"

        assert agents_pkg.AgentModelConfig is agents_defs.AgentModelConfig
        assert agents_pkg.AgentError is agents_exc.AgentError
        assert agents_pkg.AgentValidationError is agents_exc.AgentValidationError

        for removed_exc in (
            "AgentRegistrationError",
            "AgentNotFoundError",
            "SchemaConversionError",
        ):
            assert not hasattr(agents_exc, removed_exc)
            assert not hasattr(agents_pkg, removed_exc)

        assert not hasattr(agents_defs, "ModelConfig")
        assert not hasattr(agents_pkg, "ModelConfig")
