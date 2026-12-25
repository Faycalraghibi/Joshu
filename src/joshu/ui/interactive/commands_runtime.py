"""Runtime execution and workflow slash commands: bashes, jobs, loop, team, subagent, btw, reviews."""

from __future__ import annotations

from pathlib import Path

from rich.table import Table
from rich.text import Text

from joshu.ui.interactive.command_registry import get_console as _console
from joshu.ui.theme import current_theme, style

REVIEW_PROMPT = """Review the current code changes in this repository.

Find them with `git status` and `git diff` (also `git diff --staged`). If the working tree is clean, review the current branch against its base (`git diff main...HEAD`, or master). Read the surrounding code where you need context.

Report, most important first:
1. Bugs: incorrect behavior, crashes, security problems, with file:line and why
2. Risky spots: missing error handling, edge cases, missing tests
3. Brief suggestions (only if worthwhile)

Don't modify any files. If there is nothing to review, say so."""


SECURITY_REVIEW_PROMPT = """Do a security review of the current code changes in this repository.

Find them with `git status`, `git diff` and `git diff --staged`; if the working tree is clean, review the current branch against its base (`git diff main...HEAD`, or master). Read the surrounding code to understand how data flows in.

Look for: injection (SQL, shell, template, path traversal), missing authentication or authorization checks, secrets or credentials in code or logs, unsafe deserialization, SSRF and unvalidated URLs, insecure defaults (debug on, permissive CORS, weak crypto), unsafe file handling, and dependency changes that add risk.

For each finding give: severity (high / medium / low), file:line, how it could be exploited, and the fix. Only report issues you can point to in the code; say so if you find none. Don't modify any files."""


PR_COMMENTS_PROMPT = """Bring the review comments of {target} into this conversation.

Use the GitHub CLI: `gh pr view {ref}--json number,title,url,reviews,comments` for the review summaries and general comments, then `gh api repos/{{owner}}/{{repo}}/pulls/<number>/comments` for the inline code comments (get owner and repo with `gh repo view --json owner,name`).

Summarize them grouped by file, with line numbers, the reviewer and what they ask for. Mark which ones look resolved by the current code and which still need work, and suggest how to address each open one. Don't change any files yet."""


class RuntimeCommands:
    """Mixin for CommandHandler: background jobs, shells, teams, loops, and review prompts."""

    def cmd_bashes(self, arg: str = "") -> bool:
        from joshu.tools.shell_tool import (
            list_background_processes,
            stop_background_process,
        )

        console = _console()
        theme = current_theme()
        parts = arg.split()
        if len(parts) == 2 and parts[0] == "kill":
            result = stop_background_process(parts[1])
            console.print(result.get("message") or result.get("error"), highlight=False)
            return True
        processes = list_background_processes()
        if not processes:
            console.print("No background commands. The agent starts them for long-running tasks.")
            return True
        if not arg.strip():
            from joshu.ui.menu import can_show_menu

            if can_show_menu():
                from joshu.ui.shell_viewer import run_viewer

                run_viewer()
                return True
        table = Table.grid(padding=(0, 2))
        for _ in range(4):
            table.add_column(no_wrap=True)
        for info in processes:
            code = info.process.poll()
            state = (
                Text("● running", style=style(theme.success))
                if code is None
                else Text(f"○ exited {code}", style="dim")
            )
            command = info.command if len(info.command) <= 60 else info.command[:57] + "..."
            table.add_row(info.process_id, state, info.started_at[11:19], Text(command))
        console.print(Text("Background commands", style="bold"))
        console.print(table)
        console.print(Text("/bashes kill <id> stops one, /bashes list prints this.", style="dim"))
        return True

    def cmd_background(self, arg: str = "") -> bool:
        """/background <request>: run it detached, in its own worktree."""
        from joshu.ui.cli_jobs import JobCommands

        mode = self.interactive_mode.config_manager.get("permission_mode", "default")
        JobCommands(_console()).start(
            arg,
            Path.cwd(),
            permission_mode=mode if mode in ("accept_edits", "bypass") else "accept_edits",
            model=getattr(self.interactive_mode, "model", None),
        )
        return True

    def cmd_jobs(self, arg: str = "") -> bool:
        """/jobs [show|apply|stop|log <id>]"""
        from joshu.ui.cli_jobs import JobCommands

        JobCommands(_console()).run(arg)
        return True

    def cmd_loop(self, arg: str = "") -> bool:
        """/loop [interval] <prompt> | stop: repeat a prompt (joshu.ui.interactive.loop)."""
        from .loop import (
            MAX_SECONDS,
            MIN_SECONDS,
            Loop,
            describe,
            parse_loop_args,
            short_duration,
        )

        mode = self.interactive_mode
        arg = arg.strip()
        if arg.lower() in ("stop", "off", "cancel", "end"):
            if mode.loop is None:
                _console().print("No loop is running.")
            else:
                _console().print(f"Stopped the loop after {mode.loop.runs} run(s).")
                mode.loop = None
                cancel_mode = getattr(mode, "_cancel_loop_timer", None)
                if callable(cancel_mode):
                    cancel_mode()
                try:
                    from joshu.ui.interactive.tui import active_tui

                    tui = active_tui()
                    if tui is not None:
                        tui._cancel_loop_timer()
                except Exception:
                    pass
            return True
        if not arg:
            if mode.loop is not None:
                _console().print(
                    f"Looping: {mode.loop.prompt}  ({describe(mode.loop)}, "
                    f"{mode.loop.runs} run(s); /loop stop ends it)"
                )
            else:
                _console().print(
                    "Usage: /loop [interval] <prompt>  e.g. /loop 5m check the CI and fix what "
                    "broke (default every 10m; /loop stop ends it)"
                )
            return True
        seconds, prompt = parse_loop_args(arg)
        if not prompt:
            _console().print("Usage: /loop [interval] <prompt>")
            return True
        if not MIN_SECONDS <= seconds <= MAX_SECONDS:
            _console().print(
                f"The interval must be between {short_duration(MIN_SECONDS)} and "
                f"{short_duration(MAX_SECONDS)}."
            )
            return True
        replaced = " (replaces the previous loop)" if mode.loop is not None else ""
        mode.loop = Loop(prompt, seconds)
        _console().print(
            f"Looping every {short_duration(seconds)}{replaced}: runs now, then "
            f"{short_duration(seconds)} after each run ends. /loop stop ends it."
        )
        return True

    def cmd_team(self, arg: str = "") -> bool:
        """/team [<name> <message>]: the team (joshu.core.team), or a message to a teammate."""
        agent = self.interactive_mode.agent
        team = getattr(agent, "team", None)
        if team is None:
            _console().print(
                'No team yet. Ask for one ("split this between a few teammates"): the agent '
                "starts teammates with spawn_teammate."
            )
            return True
        name, _, message = arg.strip().partition(" ")
        if not name:
            _console().print(team.describe(), markup=False, highlight=False)
            return True
        if not message.strip():
            _console().print("Usage: /team <name> <message>")
            return True
        _console().print(team.send("user", name.lower(), message.strip()))
        return True

    def cmd_subagent(self, arg: str = "") -> bool:
        """/subagent <name> <task>: run a sub-agent yourself."""
        from joshu.core.agent import BUILTIN_SUBAGENTS

        name, _, task = arg.strip().partition(" ")
        if not name or not task.strip():
            self.interactive_mode._show_message(
                "Usage: /subagent <name> <task>   (/agents lists them: "
                + ", ".join(BUILTIN_SUBAGENTS)
                + ", and yours)"
            )
            return True
        mode = self.interactive_mode
        if not mode._ensure_agent():
            return True
        in_tui = False
        try:
            from joshu.ui.interactive.tui import active_tui

            in_tui = active_tui() is not None
        except Exception:
            in_tui = False

        mode.agent_ui.begin_request()
        try:
            if in_tui:
                text = mode.agent.run_subagent(name, task.strip())
            else:
                from joshu.ui.key_listener import CTRL_O, KeyListener

                with KeyListener({CTRL_O: mode.agent_ui.toggle_verbose}):
                    text = mode.agent.run_subagent(name, task.strip())
        except KeyboardInterrupt:
            mode._show_message("\nInterrupted.")
            return True
        except ValueError as e:
            mode._show_message(str(e))
            return True
        finally:
            mode.agent_ui.end_request()
        mode.agent_ui.show_side_answer(task.strip(), text, title=name)
        return True

    def cmd_btw(self, arg: str = "") -> bool:
        """/btw <question>: answered from the conversation, not added to it."""
        question = arg.strip()
        if not question:
            _console().print("Usage: /btw <question>  (also while a task runs)")
            return True
        mode = self.interactive_mode
        if not mode._ensure_agent():
            return True
        try:
            answer = mode.agent.side_question(question)
        except Exception as e:
            _console().print(f"Couldn't answer: {e}")
            return True
        mode.agent_ui.show_side_answer(question, answer)
        return True

    def cmd_add_dir(self, arg: str = "") -> bool:
        from joshu.tools.filesystem_tools import add_workspace_dir, workspace_dirs

        console = _console()
        if not arg.strip():
            console.print("Working directories:")
            for directory in workspace_dirs():
                console.print(f"  {directory}", highlight=False)
            console.print("Add one with /add-dir <path>.")
            return True
        try:
            directory = add_workspace_dir(arg.strip().strip('"'))
        except ValueError as e:
            console.print(str(e), highlight=False)
            return True
        mode = self.interactive_mode
        if mode._ensure_agent():
            mode.agent._pending_notes.append(
                f"[Note: the user added the directory {directory}; you can read and edit "
                "files there using absolute paths.]"
            )
        console.print(f"Added {directory} for this session.", highlight=False)
        return True

    def cmd_ide(self, arg: str = "") -> bool:
        """/ide [status|context|enable|disable|install]: manage IDE companion integration."""
        from joshu.commands.ide import handle_ide_command
        from joshu.commands.types import ErrorActionReturn, MessageActionReturn

        parts = arg.split()
        sub = parts[0] if parts else "status"
        result = handle_ide_command(sub, parts[1:])
        console = _console()
        if isinstance(result, ErrorActionReturn):
            console.print(f"[red]{result.error_message}[/red]")
        elif isinstance(result, MessageActionReturn):
            console.print(result.message)
        return True

    def cmd_review(self, arg: str = "") -> bool:
        mode = self.interactive_mode
        if not mode._ensure_agent():
            return True
        prompt = REVIEW_PROMPT + (f"\n\nFocus on: {arg.strip()}" if arg.strip() else "")
        return mode._run_agent(prompt)

    def cmd_security_review(self, arg: str = "") -> bool:
        return self._run_prompt(SECURITY_REVIEW_PROMPT, arg)

    def cmd_pr_comments(self, arg: str = "") -> bool:
        number = arg.strip().lstrip("#")
        if number and not number.isdigit():
            _console().print("Usage: /pr-comments [number]")
            return True
        target = f"pull request #{number}" if number else "the pull request for the current branch"
        prompt = PR_COMMENTS_PROMPT.format(target=target, ref=f"{number} " if number else "")
        return self._run_prompt(prompt, "")

    def _run_prompt(self, prompt: str, focus: str) -> bool:
        mode = self.interactive_mode
        if not mode._ensure_agent():
            return True
        if focus.strip():
            prompt += f"\n\nFocus on: {focus.strip()}"
        return mode._run_agent(prompt)
