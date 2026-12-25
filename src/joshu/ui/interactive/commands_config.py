"""Model, auth, configuration, theme, permissions, skills, plugins, MCP, and agent commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from joshu.ui.interactive.command_registry import get_console as _console
from joshu.ui.menu import can_show_menu
from joshu.ui.theme import THEMES, current_theme, style


def _run_terminal_prompt(func):
    """Run a blocking terminal prompt inside ResponsiveTUI's in_terminal() when active."""
    try:
        from joshu.ui.interactive.tui import active_tui

        tui = active_tui()
    except Exception:
        tui = None
    if tui is not None:
        return tui.run_in_terminal(func)
    return func()


def _confirm(question: str, default: bool) -> bool:
    """Yes / no with the arrow menu, or typed without a terminal."""
    from joshu.ui.menu import MenuUnavailable, menu

    options = [(True, "Yes"), (False, "No")]
    try:
        return bool(menu(question, options if default else options[::-1], cancel=False))
    except MenuUnavailable:
        prompt_text = f"{question} [{'Y/n' if default else 'y/N'}] "
        try:
            answer = _run_terminal_prompt(lambda: input(prompt_text)).strip().lower()
        except EOFError:
            return False
        return default if not answer else answer in ("y", "yes")


def _pick_skills(names: List[str]) -> List[str]:
    """Menu for a source with several skills: one of them, or all."""
    from joshu.ui.menu import MenuUnavailable, menu

    options = [((name,), name) for name in names] + [(tuple(names), f"All {len(names)} skills")]
    options.append(((), "Cancel"))
    try:
        return list(menu("Which skill should be installed?", options, cancel=()))
    except (EOFError, KeyboardInterrupt, MenuUnavailable):
        return []


def _preview_theme(name: str) -> None:
    from joshu.ui.agent_ui import render_diff

    theme = THEMES[name]
    console = _console()
    sample = "--- a/x.py\n+++ b/x.py\n@@ -1,2 +1,2 @@\n def total(items):\n-    return sum(items) + 1\n+    return sum(items)\n"
    console.print(
        Panel(
            Group(
                Text.assemble(("● ", style(theme.accent)), ("Update", "bold"), "(x.py)"),
                render_diff(sample, 10),
            ),
            title=theme.label,
            border_style=style(theme.accent),
            expand=False,
        )
    )


class ConfigCommands:
    """Mixin for CommandHandler: models, settings, permissions, and extensions."""

    def cmd_model(self, arg: str = "") -> bool:
        self.handle_model_command(f"/model {arg}".strip())
        return True

    def handle_model_command(self, command: str):
        """
        /model shows the model in use; /model <id-or-name> switches this
        conversation to it (joshu use <model> makes it the default).
        """
        from joshu.core.llm_client import LLMError, create_chat_client

        show = self.interactive_mode._show_message
        parts = command.split(maxsplit=1)
        agent = self.interactive_mode.agent
        if len(parts) == 1:
            current = getattr(agent.client, "model", None) if agent else None
            show(f"Model: {current or self.config_manager.get('model')}")
            show("Switch: /model <id or named model>   List: /models [search]")
            return

        model = parts[1].strip()
        try:
            client = create_chat_client(model)
        except LLMError as e:
            show(f"Can't use {model}: {e}")
            return

        self.interactive_mode.model = model
        if agent is not None:
            agent.client = client
            from joshu.core.model_catalog import known_context_window

            window = getattr(client, "context_window", None) or (
                None
                if self.config_manager.is_set("context_window")
                else known_context_window(client.model)
            )
            if window:
                agent.context_window = window
        show(f"Switched to {client.model} for this conversation (joshu use {model} to keep it).")

    def cmd_models(self, arg: str = "") -> bool:
        return self.handle_models_list(f"/models {arg}".strip())

    def handle_models_list(self, command: str) -> bool:
        """/models [search]: models the configured provider serves."""
        from joshu.core.model_catalog import CatalogError, filter_models, list_models
        from joshu.core.providers import DEFAULT_PROVIDER, ProviderError, get_providers

        show = self.interactive_mode._show_message
        search = command[len("/models") :].strip() or None
        name = self.config_manager.get("provider") or DEFAULT_PROVIDER
        try:
            provider = get_providers(self.config_manager.get("providers") or {})[name]
            models = filter_models(list_models(provider), search)
        except (CatalogError, ProviderError, KeyError) as e:
            show(f"Can't list models: {e}")
            return True

        lines = [f"{name}: {len(models)} models" + (f" matching '{search}'" if search else "")]
        for m in models[:30]:
            tools = {True: "tools", False: "no tools", None: ""}[m.tools]
            free = "free" if m.free else ""
            details = ", ".join(x for x in (tools, free) if x)
            lines.append(f"  {m.id}" + (f"  ({details})" if details else ""))
        if len(models) > 30:
            lines.append(f"  ... {len(models) - 30} more; narrow with /models <search>")
        show("\n".join(lines))
        return True

    def cmd_login(self, arg: str = "") -> bool:
        """/login [provider]: save its API key in ~/.joshu/.env."""
        from joshu.core.credentials import save_key

        provider = self._provider(arg)
        if provider is None:
            return True
        if not provider.requires_key:
            _console().print(f"{provider.name} doesn't need an API key.")
            return True
        variable = provider.api_key_env or f"{provider.name.upper().replace('-', '_')}_API_KEY"
        from joshu.ui.menu import can_show_menu

        if not can_show_menu():
            _console().print(
                f"/login needs a terminal to type the key into. Or set {variable} in your "
                "environment or the project's .env."
            )
            return True
        try:
            from prompt_toolkit import prompt as ask

            key = _run_terminal_prompt(
                lambda: ask(f"{provider.name} API key ({variable}): ", is_password=True)
            ).strip()
        except (EOFError, KeyboardInterrupt):
            key = ""
        if not key:
            _console().print("No key entered; nothing changed.")
            return True
        if not provider.api_key_env:
            self._set_key_variable(provider.name, variable)
        path = save_key(variable, key)
        self._refresh_client()
        _console().print(f"Saved {variable} in {path} (shown to no one). {provider.name} is ready.")
        return True

    def cmd_logout(self, arg: str = "") -> bool:
        """/logout [provider]"""

        from joshu.core.credentials import remove_key

        provider = self._provider(arg)
        if provider is None:
            return True
        variable = provider.api_key_env or f"{provider.name.upper().replace('-', '_')}_API_KEY"
        if remove_key(variable):
            _console().print(f"Removed {variable} from Joshu's saved keys.")
        else:
            _console().print(f"No saved key for {provider.name} ({variable}).")
        if os.environ.get(variable):
            _console().print(
                f"{variable} is still set in your environment or the project's .env; "
                "remove it there to log out completely."
            )
        return True

    def _provider(self, arg: str):
        from joshu.core.providers import DEFAULT_PROVIDER, get_providers

        config = self.interactive_mode.config_manager
        providers = get_providers(config.get("providers") or {})
        name = arg.strip() or str(config.get("provider") or DEFAULT_PROVIDER)
        if name not in providers:
            _console().print(f"Unknown provider '{name}'. Known: {', '.join(sorted(providers))}")
            return None
        return providers[name]

    def _set_key_variable(self, name: str, variable: str) -> None:
        config = self.interactive_mode.config_manager
        custom = dict(config.get("providers") or {})
        custom[name] = {**(custom.get(name) or {}), "api_key_env": variable}
        config.set("providers", custom)
        config.save_config()

    def _refresh_client(self) -> None:
        """Let the running conversation use the new key."""
        agent = self.interactive_mode.agent
        if agent is None:
            return
        from joshu.core.llm_client import LLMError, create_chat_client

        try:
            agent.client = create_chat_client(getattr(agent.client, "model", None))
        except LLMError:
            pass

    def cmd_config(self, arg: str = "") -> bool:
        self.handle_config_command(f"/config {arg}".strip())
        return True

    def handle_config_command(self, command: str):
        """Handle configuration commands."""
        from joshu.core.config import DEFAULT_CONFIG

        parts = command.split(maxsplit=2)
        known = set(DEFAULT_CONFIG) | set(self.config_manager.config.to_dict())
        if len(parts) >= 2 and parts[1] not in known:
            close = sorted(k for k in known if parts[1].lower() in k or k in parts[1].lower())
            hint = f" Did you mean: {', '.join(close[:5])}?" if close else " /config lists them."
            self.interactive_mode._show_message(f"Unknown setting '{parts[1]}'.{hint}")
            return
        if len(parts) == 1:
            config_dict = self.config_manager.config.to_dict()
            config_str = json.dumps(config_dict, indent=2)
            self.interactive_mode._show_message(config_str)
        elif len(parts) == 2:
            key = parts[1]
            value = self.config_manager.get(key)
            self.interactive_mode._show_message(f"{key}: {value}")
        else:
            key, value = parts[1], parts[2]
            if value.lower() in ("true", "false"):
                value = value.lower() == "true"
            elif value.isdigit():
                value = int(value)
            elif value.replace(".", "", 1).isdigit():
                value = float(value)

            if self.config_manager.set(key, value):
                self.config_manager.save_config()
                if key == "vim_mode":
                    self.interactive_mode.vim_enabled = bool(value)
                    from joshu.ui.interactive.tui import active_tui

                    tui = active_tui()
                    if tui is not None:
                        tui.sync_editing_mode()
                elif key == "theme":
                    if hasattr(self.interactive_mode, "_init_prompt_toolkit"):
                        from joshu.ui.interactive.prompt import get_style

                        self.interactive_mode.style = get_style()
                    from joshu.ui.interactive.tui import active_tui

                    tui = active_tui()
                    if tui is not None:
                        tui.sync_theme()
                self.interactive_mode._show_message(f"Set {key} = {value}")
            else:
                self.interactive_mode._show_message(
                    f"Invalid configuration key or value type: {key}={value!r}"
                )

    def cmd_theme(self, arg: str = "") -> bool:
        console = _console()
        name = arg.strip().lower()
        if not name:
            name = self._pick_theme()
            if not name:
                return True
        if name not in THEMES:
            console.print(f"Unknown theme '{name}'. Themes: {', '.join(THEMES)}")
            return True
        self.config_manager.set("theme", name)
        self.config_manager.save_config()
        mode = self.interactive_mode
        if hasattr(mode, "_init_prompt_toolkit"):
            from joshu.ui.interactive.prompt import get_style

            mode.style = get_style()
        from joshu.ui.interactive.tui import active_tui

        tui = active_tui()
        if tui is not None:
            tui.sync_theme()
        _preview_theme(name)
        console.print(f"Theme set to {THEMES[name].label}.", highlight=False)
        return True

    def _pick_theme(self) -> Optional[str]:
        current = current_theme().name
        options = [(name, theme.label) for name, theme in THEMES.items()]
        try:
            from joshu.ui.menu import MenuUnavailable, menu

            return menu("Choose a theme:", options, default=current)
        except (EOFError, KeyboardInterrupt):
            return None
        except (ImportError, MenuUnavailable):
            pass
        _console().print("Themes: " + ", ".join(THEMES) + "  (/theme <name>)")
        return None

    def cmd_vim(self, arg: str = "") -> bool:
        mode = self.interactive_mode
        mode.vim_enabled = not getattr(mode, "vim_enabled", False)
        self.config_manager.set("vim_mode", mode.vim_enabled)
        self.config_manager.save_config()
        from joshu.ui.interactive.tui import active_tui

        tui = active_tui()
        if tui is not None:
            tui.sync_editing_mode()
        state = (
            "on from the next prompt: Esc for NORMAL mode, i to insert"
            if mode.vim_enabled
            else "off"
        )
        _console().print(f"Vim keys {state}.", highlight=False)
        return True

    def cmd_effort(self, arg: str = "") -> bool:
        """/effort [low|medium|high|xhigh|max|auto]: the reasoning effort, saved."""
        show = self.interactive_mode._show_message
        levels = ["auto", "low", "medium", "high", "xhigh", "max"]
        current = self.config_manager.get("effort") or "auto"
        name = arg.strip().lower()
        if not name:
            name = self._pick("Reasoning effort:", [(n, n) for n in levels], current) or ""
            if not name:
                show(
                    f"Effort: {current}. Set it with /effort <level> "
                    f"({', '.join(levels)}; auto is the provider's default)."
                )
                return True
        if not self.config_manager.set("effort", name):
            show(f"Unknown effort '{name}'. Levels: {', '.join(levels)}")
            return True
        self.config_manager.save_config()
        agent = self.interactive_mode.agent
        if agent is not None:
            agent.effort = self.config_manager.get("effort") or ""
        show(
            f"Effort set to {name}. Models without an effort setting ignore it; "
            "OpenAI-style providers use high for xhigh and max."
        )
        return True

    def cmd_output_style(self, arg: str = "") -> bool:
        from joshu.core.output_styles import available_styles

        console = _console()
        styles = available_styles()
        name = arg.strip().lower()
        if not name:
            current = self.config_manager.get("output_style") or "default"
            name = self._pick(
                "Choose an output style:",
                [(n, f"{n}: {s.description}") for n, s in styles.items()],
                current,
            )
            if not name:
                for n, s in styles.items():
                    marker = "●" if n == current else " "
                    console.print(f" {marker} {n:<12} {s.description}", highlight=False)
                console.print("Set one with /output-style <name>.")
                return True
        if name not in styles:
            console.print(f"Unknown style '{name}'. Styles: {', '.join(styles)}", highlight=False)
            return True
        self.config_manager.set("output_style", name)
        self.config_manager.save_config()
        agent = self.interactive_mode.agent
        if agent is not None:
            agent.refresh_system_prompt()
        console.print(f"Output style: {name}.", highlight=False)
        return True

    def _pick(self, question: str, options: List[tuple], default: Optional[str]) -> Optional[str]:
        try:
            from joshu.ui.menu import MenuUnavailable, menu

            return menu(question, options, default=default)
        except (EOFError, KeyboardInterrupt):
            return None
        except (ImportError, MenuUnavailable):
            pass
        return None

    def cmd_statusline(self, arg: str = "") -> bool:
        console = _console()
        command = arg.strip()
        if not command:
            current = self.config_manager.get("statusline") or ""
            console.print(
                f"Status line command: {current}" if current else "No status line command set.",
                highlight=False,
            )
            console.print(
                "Set one with /statusline <command>; it gets the session as JSON on stdin "
                "and its first output line is shown under the input. /statusline off removes it.",
                highlight=False,
            )
            return True
        if command in ("off", "none", "clear"):
            command = ""
        self.config_manager.set("statusline", command)
        self.config_manager.save_config()
        statusline = getattr(self.interactive_mode, "statusline", None)
        if statusline is not None:
            statusline.reset()
        console.print("Status line removed." if not command else "Status line set.")
        return True

    def cmd_sandbox(self, arg: str = "") -> bool:
        from joshu.core.sandbox import MODES, backend_available, configure_shell_sandbox

        console = _console()
        current = dict(self.config_manager.get("shell_sandbox") or {})
        mode = arg.strip().lower()
        if not mode:
            console.print(f"Shell sandbox: {current.get('mode', 'off')}", highlight=False)
            for backend in ("bubblewrap", "seatbelt", "docker"):
                available = backend_available(backend)
                console.print(
                    f"  {'✓' if available else '✗'} {backend}"
                    + ("" if available else "  (not available here)"),
                    highlight=False,
                )
            console.print(f"Set it with /sandbox <{'|'.join(MODES)}>.", highlight=False)
            return True
        if mode not in MODES:
            console.print(f"Unknown mode '{mode}'. Modes: {', '.join(MODES)}", highlight=False)
            return True
        current["mode"] = mode
        self.config_manager.set("shell_sandbox", current)
        self.config_manager.save_config()
        sandbox, auto_allow, warning = configure_shell_sandbox(current, Path.cwd())
        agent = self.interactive_mode.agent
        if agent is not None:
            agent.permissions.sandboxed_shell = auto_allow
        if warning:
            console.print(warning, highlight=False)
        elif sandbox is not None:
            console.print(f"Sandbox on: {sandbox.describe()}", highlight=False)
        else:
            console.print("Sandbox off: shell commands run directly and ask for approval.")
        return True

    def cmd_hooks(self, arg: str = "") -> bool:
        from joshu.hooks.dispatcher import configure_hooks_from_settings
        from joshu.hooks.events import HookEvent

        console = _console()
        hooks: Dict[str, List[Any]] = {
            str(k): list(v) if isinstance(v, list) else [v]
            for k, v in (self.config_manager.get("hooks") or {}).items()
        }
        events = [e.value for e in HookEvent]
        parts = arg.split(maxsplit=2)

        if parts and parts[0] in ("add", "remove"):
            if len(parts) < 3 or parts[1] not in events:
                console.print(
                    "Usage: /hooks add <event> <command>  or  /hooks remove <event> <n>\n"
                    f"Events: {', '.join(events)}",
                    highlight=False,
                )
                return True
            event = parts[1]
            if parts[0] == "add":
                hooks.setdefault(event, []).append(parts[2])
                message = f"Added a {event} hook."
            else:
                entries = hooks.get(event, [])
                if not parts[2].isdigit() or not 1 <= int(parts[2]) <= len(entries):
                    console.print(f"No {event} hook number {parts[2]}.", highlight=False)
                    return True
                entries.pop(int(parts[2]) - 1)
                if not entries:
                    hooks.pop(event, None)
                message = f"Removed {event} hook {parts[2]}."
            self.config_manager.set("hooks", hooks)
            self.config_manager.save_config()
            for problem in configure_hooks_from_settings(hooks):
                console.print(f"Hook configuration: {problem}", highlight=False)
            console.print(message, highlight=False)
            return True

        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True, style=style(current_theme().accent))
        table.add_column()
        for event in events:
            entries = hooks.get(event, [])
            if not entries:
                table.add_row(event, Text("-", style="dim"))
            for number, entry in enumerate(entries, 1):
                command = entry.get("command") if isinstance(entry, dict) else entry
                table.add_row(event if number == 1 else "", Text(f"{number}. {command}"))
        console.print(Text("Hooks", style="bold"))
        console.print(table)
        console.print(
            Text(
                "/hooks add <event> <command> · /hooks remove <event> <n> · see docs/hooks.md",
                style="dim",
            )
        )
        return True

    def cmd_permissions(self, arg: str = "") -> bool:
        return self.handle_permissions_command(f"/permissions {arg}".strip())

    def handle_permissions_command(self, command: str) -> bool:
        """Show or set the agent permission mode: /permissions [default|accept_edits|bypass]."""
        from joshu.core.permissions import PermissionMode

        parts = command.split(maxsplit=2)
        if len(parts) == 1:
            current = self.config_manager.get("permission_mode", "default")
            rules = self.config_manager.get("permissions") or {}
            allow = ", ".join(rules.get("allow") or []) or "none"
            deny = ", ".join(rules.get("deny") or []) or "none"
            ask = ", ".join(rules.get("ask") or []) or "none"
            agent = self.interactive_mode.agent
            saved = agent.permissions.saved_approvals() if agent is not None else {}
            remembered = ", ".join([*saved.get("tools", []), *saved.get("commands", [])]) or "none"
            self.interactive_mode._show_message(
                f"Permission mode: {current}\n"
                "  default      - ask before edits, shell commands and other risky tools\n"
                "  accept_edits - file edits run without asking; shell still asks\n"
                "  bypass       - everything runs; commands flagged unsafe still ask\n"
                "Use /plan for read-only mode.\n"
                f"Saved rules: allow {allow}; ask {ask}; deny {deny}\n"
                f"Don't-ask-again answers for this project: {remembered}\n"
                "Add one: /permissions allow run_shell_command(git status*)\n"
                "         /permissions ask run_shell_command(git push*)\n"
                "         /permissions deny write_file(.env*)\n"
                "Forget this project's answers: /permissions forget"
            )
            return True

        if parts[1] in ("allow", "deny", "ask"):
            return self._add_permission_rule(parts[1], parts[2] if len(parts) > 2 else "")

        if parts[1] == "forget":
            agent = self.interactive_mode.agent
            if agent is not None:
                agent.permissions.forget_saved_approvals()
            self.interactive_mode._show_message("Forgot the saved answers for this project.")
            return True

        try:
            mode = PermissionMode.from_string(parts[1])
        except ValueError as e:
            self.interactive_mode._show_message(str(e))
            return True
        if mode == PermissionMode.PLAN:
            self.interactive_mode._show_message("Use /plan to switch to read-only plan mode.")
            return True

        self.config_manager.set("permission_mode", mode.value)
        self.config_manager.save_config()
        agent = self.interactive_mode.agent
        if agent is not None and self.interactive_mode.interaction_mode != "plan":
            agent.set_mode(mode)
        self.interactive_mode._show_message(f"Permission mode set to {mode.value}.")
        return True

    def _add_permission_rule(self, kind: str, text: str) -> bool:
        """Save an allow/ask/deny rule to the user config and apply it now."""
        from joshu.core.permissions import PermissionRule, PermissionRules

        show = self.interactive_mode._show_message
        try:
            rule = PermissionRule.parse(text)
        except ValueError as e:
            show(str(e))
            return True

        rules = dict(self.config_manager.get("permissions") or {})
        entries = list(rules.get(kind) or [])
        if str(rule) not in entries:
            entries.append(str(rule))
        rules[kind] = entries
        self.config_manager.set("permissions", rules)
        self.config_manager.save_config()

        agent = self.interactive_mode.agent
        if agent is not None:
            agent.permissions.rules = PermissionRules.from_config(rules)
        show(f"Saved: {kind} {rule}")
        return True

    def cmd_skills(self, arg: str = "") -> bool:
        action, _, rest = arg.strip().partition(" ")
        if action in ("add", "install"):
            return self.handle_skill_add(rest)
        if action in ("remove", "rm", "uninstall"):
            return self.handle_skill_remove(rest)
        return self.handle_skills_list()

    def handle_skills_list(self) -> bool:
        """List available skills."""
        from joshu.core.skills import discover_skills, skill_dirs

        skills = discover_skills()
        if not skills:
            dirs = ", ".join(str(d) for d, _ in skill_dirs())
            self.interactive_mode._show_message(
                f"No skills. Add <name>/SKILL.md (with a name and description) to one of: {dirs}"
            )
            return True
        lines = ["Skills (the agent loads one when a task matches; /<name> runs it):"]
        for name, skill in sorted(skills.items()):
            scope = skill.scope if skill.model_invocable else f"{skill.scope}, /{name} only"
            lines.append(f"  /{name:<16} {skill.description}  [{scope}]")
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def handle_skill_add(self, text: str) -> bool:
        """/skills add <source> [--skill name] [-g]: download skills and install them."""
        from joshu.core.skill_install import (
            SkillInstallError,
            describe,
            install_skills,
            parse_add_command,
        )

        show = self.interactive_mode._show_message
        try:
            request = parse_add_command(text)
            show(f"Fetching skills from {request.source}...")
            result = install_skills(request, pick=_pick_skills if can_show_menu() else None)
        except SkillInstallError as e:
            show(str(e))
            return True
        show(describe(result, request))
        self._skills_changed()
        return True

    def handle_skill_remove(self, text: str) -> bool:
        """/skills remove <name> [-g]"""
        from joshu.core.skill_install import SkillInstallError, remove_skill

        words = text.split()
        names = [w for w in words if not w.startswith("-")]
        if len(names) != 1:
            self.interactive_mode._show_message("Usage: /skills remove <name> [-g]")
            return True
        try:
            path = remove_skill(names[0], global_=bool({"-g", "--global"} & set(words)))
        except SkillInstallError as e:
            self.interactive_mode._show_message(str(e))
            return True
        self.interactive_mode._show_message(f"Removed skill '{names[0]}' ({path})")
        self._skills_changed()
        return True

    def _skills_changed(self) -> None:
        """Let the running agent and the / menu see installed or removed skills."""
        agent = self.interactive_mode.agent
        if agent is not None:
            agent.reload_skills()
        refresh = getattr(self.interactive_mode, "_init_prompt_toolkit", None)
        if callable(refresh):
            refresh()

    def _skills(self) -> Dict[str, Any]:
        try:
            from joshu.core.skills import discover_skills

            return discover_skills()
        except Exception:
            return {}

    def cmd_plugin(self, arg: str = "") -> bool:
        """/plugin: the `joshu plugin` commands inside a session."""
        from joshu.ui.cli_plugins import PluginCommands

        commands = PluginCommands(
            _console(),
            _confirm,
            applies="It works in this session now.",
        )
        commands.run(arg)
        words = arg.split()
        if words and words[0] in (
            "install",
            "add",
            "i",
            "remove",
            "uninstall",
            "rm",
            "update",
            "enable",
            "disable",
        ):
            self._plugins_changed()
        return True

    def _plugins_changed(self) -> None:
        """Let the running session use what was installed or removed."""
        from joshu.hooks import configure_hooks_from_settings

        configure_hooks_from_settings(self.interactive_mode.config_manager.get("hooks") or {})
        from joshu.mcp.startup import load_new_mcp_servers

        load_new_mcp_servers(report=lambda line: _console().print(f"[dim]{line}[/dim]"))
        agent = self.interactive_mode.agent
        if agent is not None:
            from joshu.core.subagents import discover_subagents

            agent.subagents = discover_subagents(agent.cwd)
            agent.reload_skills()
        refresh = getattr(self.interactive_mode, "_init_prompt_toolkit", None)
        if callable(refresh):
            refresh()

    def cmd_mcp(self, arg: str = "") -> bool:
        console = _console()
        theme = current_theme()
        status = self._mcp_status()
        if not status:
            console.print(
                "No MCP servers. Add them with `joshu mcp add` or in config/mcp.json "
                "(see docs/mcp-servers.md)."
            )
            return True
        counts: Dict[str, int] = {}
        try:
            from joshu.core.tool_registry import ToolRegistry

            for spec in ToolRegistry().get_available_tools(enabled_only=True):
                server = getattr(getattr(spec.function, "definition", None), "server_name", None)
                if server:
                    counts[server] = counts.get(server, 0) + 1
        except Exception:
            pass
        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True)
        table.add_column(no_wrap=True)
        table.add_column(justify="right")
        table.add_column(style="dim")
        from joshu.mcp.oauth import auth_status

        remote_down = False
        for name, info in sorted(status.items()):
            if not info.get("enabled", True):
                state = Text("○ disabled", style="dim")
            elif info.get("connected"):
                state = Text("● connected", style=style(theme.success))
            else:
                state = Text("○ not connected", style=style(theme.warning))
                remote_down = remote_down or bool(info.get("url"))
            target = str(info.get("url") or info.get("command") or "")
            login = auth_status(name) if info.get("url") else ""
            if login:
                target += f"  (OAuth: {login})"
            table.add_row(name, state, f"{counts.get(name, 0)} tools", target)
        console.print(Text("MCP servers", style="bold"))
        console.print(table)
        if remote_down:
            console.print(
                Text(
                    "A remote server that needs a login: run `joshu mcp login <name>`, "
                    "then start Joshu again.",
                    style="dim",
                )
            )

        from joshu.mcp.extras import list_prompts, list_resources

        prompts = list_prompts()
        if prompts:
            console.print(Text("\nPrompts (run with /server:prompt)", style="bold"))
            for prompt in prompts:
                arguments = " ".join(
                    f"<{a.get('name')}>" for a in prompt.arguments if a.get("name")
                )
                console.print(
                    Text.assemble(
                        (f"  /{prompt.command} {arguments}".rstrip(), style(theme.accent)),
                        f"  {prompt.description}",
                    )
                )
        resources = list_resources()
        if resources:
            console.print(Text("\nResources (attach with @server:uri)", style="bold"))
            for server, resource in resources[:40]:
                console.print(Text(f"  @{server}:{resource.uri}  {resource.name}"))
            if len(resources) > 40:
                console.print(Text(f"  ... and {len(resources) - 40} more", style="dim"))
        return True

    def _mcp_status(self) -> Dict[str, Dict[str, Any]]:
        try:
            from joshu.mcp.registry import get_mcp_registry

            return get_mcp_registry().get_status()
        except Exception:
            return {}

    def cmd_agents(self, arg: str = "") -> bool:
        action, _, rest = arg.strip().partition(" ")
        if action in ("new", "create", "add"):
            return self.handle_agent_new(rest)
        return self.handle_agents_list()

    def handle_agents_list(self) -> bool:
        """Built-in and defined sub-agents, and how to use them."""
        from joshu.core.agent import BUILTIN_SUBAGENTS
        from joshu.core.subagents import agent_dirs, discover_subagents

        specs = discover_subagents()
        lines = ["Sub-agents (run one with /subagent <name> <task>, or ask Joshu to delegate):"]
        for name, description in BUILTIN_SUBAGENTS.items():
            lines.append(f"  {name:<16} {description}  [built-in]")
        for name, spec in sorted(specs.items()):
            tools = ", ".join(spec.tools) if spec.tools else "read-only"
            lines.append(f"  {name:<16} {spec.description}  [tools: {tools}]")
        if not specs:
            dirs = " or ".join(str(d) for d in reversed(agent_dirs()))
            lines.append(
                f"Define your own with /agents new <name> <what it does> (files in {dirs})."
            )
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def handle_agent_new(self, text: str) -> bool:
        """/agents new <name> <description>: a sub-agent definition to edit."""
        import re as _re

        from joshu.core.subagents import AGENTS_SUBDIR

        name, _, description = text.strip().partition(" ")
        if not _re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name or ""):
            self.interactive_mode._show_message(
                "Usage: /agents new <name> <what it does>  (name: letters, digits, - or _)"
            )
            return True
        description = description.strip() or f"The {name} sub-agent"
        path = Path.cwd() / AGENTS_SUBDIR / f"{name}.md"
        if path.exists():
            self.interactive_mode._show_message(f"{path} already exists.")
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "---\n"
            f"description: {description}\n"
            "# Without `tools` it is read-only. To let it change files and run commands\n"
            "# (asking you like Joshu does), list them, e.g.:\n"
            "# tools: read_file, glob, search_file_content, replace, write_file, run_shell_command\n"
            "# model: inherit\n"
            "---\n"
            f"You are the {name} sub-agent. {description}.\n\n"
            "Work only on the task you are given, then answer with what you found or did, "
            "citing files and lines.\n",
            encoding="utf-8",
        )
        agent = getattr(self.interactive_mode, "agent", None)
        if agent is not None:
            from joshu.core.subagents import discover_subagents

            agent.subagents = discover_subagents(agent.cwd)
        self.interactive_mode._show_message(
            f"Created {path}. Edit its instructions, then run it with /subagent {name} <task>."
        )
        return True
