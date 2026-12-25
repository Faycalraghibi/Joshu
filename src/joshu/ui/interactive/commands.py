"""CommandHandler router and core interactive slash commands."""

from __future__ import annotations

import os
import platform
import re
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from joshu.ui.interactive.command_registry import (
    COMMANDS,
    GROUPS,
)
from joshu.ui.interactive.command_registry import get_console as _console
from joshu.ui.interactive.commands_config import ConfigCommands
from joshu.ui.interactive.commands_runtime import RuntimeCommands
from joshu.ui.interactive.commands_session import SessionCommands
from joshu.ui.menu import can_show_menu as can_show_menu  # noqa: F401
from joshu.ui.theme import GLYPH, current_theme, style

INIT_PROMPT = """Create or update AGENTS.md at the root of this repository: instructions for AI coding agents working here.

First explore: the README, build and dependency files (pyproject.toml, package.json, Makefile, ...), CI configuration, the source layout and a few representative files. Then write a concise AGENTS.md (under about 150 lines) covering:
- What the project is, in two or three sentences
- How to install dependencies, build, run the tests (including a single test) and lint
- The layout: main directories and what lives where
- Conventions that aren't obvious from the code: style, naming, patterns to follow, things to avoid
- Anything a newcomer would likely get wrong

Only include facts you verified in the repository; don't invent commands. If AGENTS.md (or JOSHU.md / CLAUDE.md) already exists, read it and improve it rather than starting over, keeping what is still accurate."""


SHORTCUTS_ROWS = [
    ("!", "run a shell command"),
    ("/", "commands"),
    ("@", "attach a file or image"),
    ("esc", "interrupt the agent / clear input"),
    ("shift+tab", "cycle modes: default, accept edits, auto, plan"),
    ("tab", "complete"),
    ("ctrl+r", "search history"),
    ("ctrl+c", "clear input (twice to exit)"),
    ("ctrl+d", "exit"),
]


CHANGELOG_URL = "https://github.com/Faycalraghibi/Joshu/blob/main/CHANGELOG.md"


FEEDBACK_URL = "https://github.com/Faycalraghibi/Joshu/issues/new"


GITHUB_WORKFLOW = """name: Joshu
on:
  issue_comment:
    types: [created]
  pull_request_review_comment:
    types: [created]
permissions:
  contents: write
  pull-requests: write
  issues: write
jobs:
  joshu:
    if: >-
      contains(github.event.comment.body, '@joshu') &&
      contains(fromJSON('["OWNER", "MEMBER", "COLLABORATOR"]'), github.event.comment.author_association)
    runs-on: ubuntu-latest
    timeout-minutes: 30
    steps:
      - uses: actions/checkout@v4
      - uses: Faycalraghibi/Joshu@main
        env:
          {secret}: ${{{{ secrets.{secret} }}}}
        with:
          provider: {provider}
"""


def _check(ok: Optional[bool], text: str, detail: str = "") -> Text:
    theme = current_theme()
    if ok is True:
        mark, color = "✓", theme.success
    elif ok is False:
        mark, color = "✗", theme.error
    else:
        mark, color = "!", theme.warning
    line = Text.assemble((f"  {mark} ", style(color, "bold")), text)
    if detail:
        line.append(f"  {detail}", style="dim")
    return line


def pick_rewind(requests: List[str]) -> int:
    """Arrow-key menu of past requests, newest first. Returns how many to drop (0: cancel)."""
    from joshu.ui.menu import MenuUnavailable, menu

    total = len(requests)
    options = [
        (total - index, _shorten(text, 90)) for index, text in reversed(list(enumerate(requests)))
    ]
    options.append((0, "Cancel"))
    try:
        return int(
            menu(
                "Rewind to before which request? Files the agent edited since are restored.",
                options,
                cancel=0,
            )
        )
    except (EOFError, KeyboardInterrupt):
        return 0
    except MenuUnavailable:
        return 1  # no menu: the last request, as /rewind 1


def _shorten(text: str, limit: int = 80) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def detect_terminal() -> str:
    if os.environ.get("TERM_PROGRAM") == "vscode":
        return "vscode"
    if os.environ.get("WT_SESSION"):
        return "windows-terminal"
    if os.environ.get("TERM_PROGRAM") == "iTerm.app":
        return "iterm2"
    return "other"


def terminal_instructions(terminal: str) -> str:
    common = (
        "Joshu inserts a new line with **Alt+Enter**, or **`\\` then Enter**. "
        "To use **Shift+Enter** instead, make your terminal send Alt+Enter for it:\n\n"
    )
    if terminal == "windows-terminal":
        return common + (
            "**Windows Terminal**: open Settings → *Open JSON file* and add to `actions` "
            "(newer versions: also add the key under `keybindings`):\n\n"
            "```json\n"
            '{ "command": { "action": "sendInput", "input": "\\u001b\\r" }, "keys": "shift+enter" }\n'
            "```"
        )
    if terminal == "vscode":
        return common + (
            "**VS Code terminal**: run *Preferences: Open Keyboard Shortcuts (JSON)* and add:\n\n"
            "```json\n"
            '{ "key": "shift+enter", "command": "workbench.action.terminal.sendSequence",\n'
            '  "args": { "text": "\\u001b\\r" }, "when": "terminalFocus" }\n'
            "```"
        )
    if terminal == "iterm2":
        return common + (
            "**iTerm2**: Settings → Profiles → Keys → Key Mappings → **+**, press Shift+Enter, "
            "choose *Send Escape Sequence* and type a carriage return (or pick the "
            "*Natural Text Editing* preset)."
        )
    return common + (
        "Map Shift+Enter to send `ESC` followed by `Enter` (`\\x1b\\r`) in your terminal's "
        "key settings. Supported setups: Windows Terminal, VS Code and iTerm2."
    )


def release_notes(version: str, sections: int = 2) -> Optional[str]:
    """The newest CHANGELOG sections (Unreleased and the current version), if found."""
    import joshu

    candidates = [Path(joshu.__file__).resolve().parents[2] / "CHANGELOG.md"]
    for path in candidates:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        headings = [m.start() for m in re.finditer(r"^## \[", text, flags=re.MULTILINE)]
        if not headings:
            return None
        end = headings[sections] if len(headings) > sections else len(text)
        body = text[headings[0] : end].strip()
        lines = body.splitlines()
        if len(lines) > 80:
            body = "\n".join(lines[:80]) + f"\n\n… more in {CHANGELOG_URL}"
        return f"# Joshu {version}\n\n" + body
    return None


class CommandHandler(SessionCommands, ConfigCommands, RuntimeCommands):
    """Handler for interactive slash commands."""

    def __init__(self, interactive_mode):
        self.interactive_mode = interactive_mode
        self.context_provider = interactive_mode.context_provider
        self.config_manager = interactive_mode.config_manager

    def handle_slash_command(self, command: str) -> bool:
        """Run a slash command. Returns False when the session should end (/exit)."""
        from joshu.ui.interactive.command_registry import find_command

        name, _, arg = command.strip().partition(" ")
        spec = find_command(name)
        if spec is None:
            return self.handle_custom_command(command)
        result = getattr(self, spec.method)(arg.strip())
        return True if result is None else bool(result)

    def cmd_help(self, arg: str = "") -> bool:
        self.show_help()
        return True

    def show_help(self) -> None:
        theme = current_theme()
        console = _console()
        console.print(Text.assemble((f"{GLYPH} ", style(theme.accent)), ("Joshu commands", "bold")))
        for group in GROUPS:
            table = Table.grid(padding=(0, 2))
            table.add_column(style=style(theme.accent), no_wrap=True, min_width=22)
            table.add_column()
            for command in (c for c in COMMANDS if c.group == group):
                aliases = (
                    "  " + ", ".join("/" + a for a in command.aliases) if command.aliases else ""
                )
                table.add_row(Text(command.usage), Text(command.description + aliases))
            console.print(Text(f"\n{group}", style="bold"))
            console.print(table)

        custom = self._custom_entries()
        if custom:
            table = Table.grid(padding=(0, 2))
            table.add_column(style=style(theme.secondary), no_wrap=True, min_width=22)
            table.add_column()
            for name, description in custom:
                table.add_row(Text(name), Text(description))
            console.print(Text("\nCustom commands and skills", style="bold"))
            console.print(table)

        shortcuts = Table.grid(padding=(0, 2))
        shortcuts.add_column(style=style(theme.accent), no_wrap=True, min_width=22)
        shortcuts.add_column()
        for key, description in SHORTCUTS_ROWS:
            shortcuts.add_row(Text(key), Text(description))
        console.print(Text("\nShortcuts", style="bold"))
        console.print(shortcuts)

    def _custom_entries(self) -> List[tuple]:
        entries = []
        try:
            from joshu.core.custom_commands import discover_commands
            from joshu.core.skills import discover_skills

            for name, command in sorted(discover_commands().items()):
                entries.append((f"/{name}", command.description or "custom command"))
            for name, skill in sorted(discover_skills().items()):
                entries.append((f"/{name}", f"skill: {skill.description}"))
        except Exception:
            pass
        return entries

    def cmd_status(self, arg: str = "") -> bool:
        from joshu import __version__
        from joshu.core.auto_memory import list_memories
        from joshu.core.instructions import instruction_files
        from joshu.core.providers import DEFAULT_PROVIDER

        mode = self.interactive_mode
        agent = mode.agent
        config = self.config_manager
        theme = current_theme()

        rows = [
            ("Version", f"{__version__} (Python {platform.python_version()})"),
            ("Directory", str(Path.cwd())),
            ("Session", getattr(agent, "session_id", None) or "not started"),
            ("Provider", str(config.get("provider") or DEFAULT_PROVIDER)),
            ("Model", mode.model_label() or "-"),
            ("Mode", mode.current_mode().replace("_", " ")),
            ("Theme", theme.name),
        ]
        files = [str(p) for p in instruction_files(Path.cwd())]
        rows.append(("Instructions", "\n".join(files) if files else "none (run /init)"))
        rows.append(
            (
                "Memory",
                f"{len(list_memories('project'))} project, {len(list_memories('user'))} user",
            )
        )
        rows.append(("Skills", str(len(getattr(agent, "skills", {}) or self._skills()))))
        rows.append(("MCP servers", str(len(self._mcp_status()))))
        layers = getattr(config, "layers", []) or []
        rows.append(("Config", "\n".join(f"{name}: {path}" for name, path in layers) or "-"))

        table = Table.grid(padding=(0, 2))
        table.add_column(style="dim", no_wrap=True)
        table.add_column()
        for key, value in rows:
            table.add_row(Text(key), Text(str(value)))
        _console().print(
            Panel(table, title=f"{GLYPH} Joshu status", border_style=style(theme.accent))
        )
        return True

    def cmd_doctor(self, arg: str = "") -> bool:
        from joshu.core.model_catalog import check_model, resolve_named_model
        from joshu.core.providers import DEFAULT_PROVIDER, ProviderError, get_providers

        console = _console()
        config = self.config_manager
        console.print(Text(f"{GLYPH} Checking your setup", style="bold"))

        ok_python = sys.version_info >= (3, 10)
        console.print(_check(ok_python, f"Python {platform.python_version()}"))

        try:
            providers = get_providers(config.get("providers") or {})
        except ProviderError as e:
            console.print(_check(False, "Provider configuration", str(e)))
            return True
        name = config.get("provider") or DEFAULT_PROVIDER
        model = config.get("model")
        named = resolve_named_model(model)
        if named is not None:
            name, model = named.provider, named.model
        provider = providers.get(name)
        if provider is None:
            console.print(_check(False, f"Provider '{name}'", "unknown: see joshu providers"))
            return True
        missing = provider.missing_variables()
        if missing:
            console.print(
                _check(False, f"Provider {name}", f"set {', '.join(missing)} ({provider.base_url})")
            )
            return True
        console.print(_check(True, f"Provider {name}", provider.resolved_base_url()))

        if provider.requires_key:
            source = provider.api_key_env or "api_key in config"
            if provider.api_key_command:
                source += f" or `{provider.api_key_command}`"
            has_key = provider.has_key_source()
            console.print(_check(has_key, "API key", f"{source} {'set' if has_key else 'missing'}"))
            if not has_key:
                return True

        model = model or provider.default_model
        if not model:
            console.print(_check(False, "Model", "none set: joshu use <model>"))
            return True
        with console.status(f"Checking {model}…"):
            result = check_model(provider, model)
        if not result.ok:
            console.print(_check(False, f"Model {model}", result.error[:200]))
        elif result.tool_call:
            console.print(
                _check(True, f"Model {model}", f"answers and calls tools ({result.seconds:.1f}s)")
            )
        else:
            console.print(_check(None, f"Model {model}", "answers but didn't call the test tool"))

        for tool, purpose in (
            ("git", "version control"),
            ("rg", "fast search"),
            ("node", "JavaScript checks"),
        ):
            found = shutil.which(tool)
            console.print(_check(True if found else None, tool, found or f"not found ({purpose})"))

        from joshu.core.lsp import get_lsp_manager

        for language, state in get_lsp_manager().status().items():
            ok = True if state.startswith(("running", "available")) else None
            console.print(_check(ok, f"Language server ({language})", state))

        untrusted = getattr(config, "untrusted_project_config", None)
        if untrusted is not None:
            console.print(_check(None, "Project config", f"{untrusted} ignored: run joshu trust"))
        managed = dict(getattr(config, "layers", [])).get("managed")
        if managed is not None:
            locked = ", ".join(config.locked_keys()) or "rules only"
            console.print(_check(True, "Managed settings", f"{managed} (locked: {locked})"))
        return True

    def cmd_exit(self, arg: str = "") -> bool:
        return False

    def cmd_agent(self, arg: str = "") -> bool:
        self.interactive_mode.interaction_mode = "agent"
        self.interactive_mode._show_message(
            "Agent mode: I read, edit and run commands to finish tasks, asking before edits "
            "and shell commands."
        )
        return True

    def cmd_ask(self, arg: str = "") -> bool:
        self.interactive_mode.interaction_mode = "ask"
        self.interactive_mode._show_message("Ask mode: I answer directly, without using tools.")
        return True

    def cmd_plan(self, arg: str = "") -> bool:
        self.interactive_mode.interaction_mode = "plan"
        self.interactive_mode._show_message(
            "Plan mode: I investigate with read-only tools and propose a plan without "
            "changing anything."
        )
        return True

    def cmd_search(self, arg: str = "") -> bool:
        if not arg:
            self.interactive_mode._show_message("Usage: /search <query>")
            return True
        from joshu.ui.cli_handlers import search_handler

        tui = None
        try:
            from joshu.ui.interactive.tui import active_tui

            tui = active_tui()
        except Exception:
            tui = None

        if tui is None:
            search_handler.handle_search_command(arg, max_results=None)
            return True

        has_console = hasattr(search_handler, "console")
        original_console = getattr(search_handler, "console", None)
        if has_console:
            search_handler.console = _console()
        try:
            search_handler.handle_search_command(arg, max_results=None)
        finally:
            if has_console:
                search_handler.console = original_console
        return True

    def cmd_init(self, arg: str = "") -> bool:
        return self.handle_init_command(f"/init {arg}".strip())

    def handle_init_command(self, command: str) -> bool:
        """/init [notes]: have the agent write or update AGENTS.md for this project."""
        notes = command[len("/init") :].strip()
        prompt = INIT_PROMPT + (f"\n\nThe user adds: {notes}" if notes else "")
        if not self.interactive_mode._ensure_agent():
            return True
        return self.interactive_mode._run_agent(prompt)

    def cmd_commands(self, arg: str = "") -> bool:
        return self.handle_commands_list()

    def handle_commands_list(self) -> bool:
        """List custom commands."""
        from joshu.core.custom_commands import command_dirs, discover_commands

        commands = discover_commands()
        if not commands:
            dirs = " or ".join(str(d) for d in reversed(command_dirs()))
            self.interactive_mode._show_message(
                f"No custom commands. Add .md or .toml files to {dirs}."
            )
            return True
        lines = ["Custom commands:"]
        for name, cmd in sorted(commands.items()):
            lines.append(f"  /{name:<16} {cmd.description}")
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def handle_custom_command(self, command: str) -> bool:
        """Run a custom command from .joshu/commands or ~/.joshu/commands."""
        from joshu.core.custom_commands import discover_commands, split_command

        parsed = split_command(command)
        if parsed is not None and parsed[0] in discover_commands():
            return self.interactive_mode.run_custom_command(command)
        if parsed is not None and self.run_skill(parsed[0], parsed[1]):
            return True
        name, _, rest = command.strip().lstrip("/").partition(" ")
        if ":" in name and self.run_mcp_prompt(name, rest):
            return True
        self.interactive_mode._show_message(
            f"Unknown command: {command.split()[0]} (see /help, /commands and /skills)"
        )
        return True

    def run_mcp_prompt(self, command: str, arguments: str) -> bool:
        """/server:prompt [args]: run an MCP prompt. False if there is no such prompt."""
        from joshu.mcp.extras import (
            find_prompt,
            get_prompt_text,
            parse_prompt_arguments,
        )

        prompt = find_prompt(command)
        if prompt is None:
            return False
        try:
            text = get_prompt_text(prompt, parse_prompt_arguments(prompt, arguments))
        except Exception as e:
            self.interactive_mode._show_message(str(e))
            return True
        if self.interactive_mode._ensure_agent():
            self.interactive_mode._run_agent(text)
        return True

    def run_skill(self, name: str, request: str) -> bool:
        """/<skill> [request]: run the agent with that skill. False if no such skill."""
        from joshu.core.skills import discover_skills, skill_instructions

        skill = discover_skills().get(name)
        if skill is None:
            return False
        if not self.interactive_mode._ensure_agent():
            return True
        # The instructions go straight into the request: no extra model turn
        # to load them, and no reliance on the model choosing to
        try:
            prompt = f"Use this skill for the request below.\n\n{skill_instructions(skill)}"
        except OSError as e:
            self.interactive_mode._show_message(f"Could not read skill '{name}': {e}")
            return True
        prompt += f"\n\nRequest: {request.strip() or 'apply the skill to the current project.'}"
        self.interactive_mode._run_agent(prompt)
        return True

    def cmd_install_github_action(self, arg: str = "") -> bool:
        """/install-github-action: write .github/workflows/joshu.yml."""
        from joshu.core.providers import DEFAULT_PROVIDER, get_providers

        path = Path.cwd() / ".github" / "workflows" / "joshu.yml"
        if path.exists():
            _console().print(f"{path} already exists; edit it, or delete it to start over.")
            return True
        config = self.interactive_mode.config_manager
        provider_name = str(config.get("provider") or DEFAULT_PROVIDER)
        provider = get_providers(config.get("providers") or {}).get(provider_name)
        variable = (provider.api_key_env if provider else None) or "NVIDIA_API_KEY"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            GITHUB_WORKFLOW.format(provider=provider_name, secret=variable), encoding="utf-8"
        )
        _console().print(
            f"Wrote {path}.\nNext: add the repository secret {variable} (Settings > Secrets and "
            "variables > Actions), commit the file, then comment `@joshu <request>` on an issue "
            "or pull request."
        )
        return True

    def cmd_feedback(self, arg: str = "") -> bool:
        """/feedback [text]: open a pre-filled GitHub issue."""
        import urllib.parse
        import webbrowser

        from joshu import __version__

        body = (
            f"{arg.strip()}\n\n---\nJoshu {__version__}, Python {sys.version.split()[0]}, "
            f"{platform.system()} {platform.release()}, model "
            f"{self.interactive_mode.model_label() or '?'}"
        )
        url = (
            FEEDBACK_URL
            + "?"
            + urllib.parse.urlencode({"title": arg.strip()[:80] or "Feedback", "body": body})
        )
        opened = False
        try:
            opened = webbrowser.open(url)
        except Exception:
            opened = False
        _console().print(
            "Opened a new issue in your browser." if opened else f"Open this link: {url}"
        )
        return True

    def cmd_terminal_setup(self, arg: str = "") -> bool:
        console = _console()
        terminal = detect_terminal()
        from rich.markdown import Markdown

        console.print(Markdown(terminal_instructions(terminal)))
        return True

    def cmd_release_notes(self, arg: str = "") -> bool:
        from joshu import __version__

        console = _console()
        notes = release_notes(__version__)
        if notes is None:
            console.print(f"Release notes: {CHANGELOG_URL}", highlight=False)
            return True
        from rich.markdown import Markdown

        console.print(Markdown(notes))
        return True
