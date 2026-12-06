"""Session, history, rewind, compaction, export, and memory slash commands."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from rich.table import Table
from rich.text import Text

from joshu.ui.theme import current_theme, style


def _looks_like_id(text: str) -> bool:
    """A session id or a prefix of one: one word of at least 4 hex digits."""
    return len(text) >= 4 and all(c in "0123456789abcdef" for c in text.lower())


def _console():
    from joshu.ui import display

    return display.console


class SessionCommands:
    """Mixin for CommandHandler: session lifecycle, history, export, and memory."""

    def cmd_session(self, arg: str = "") -> bool:
        return self.handle_session_command(f"/session {arg}".strip())

    def handle_session_command(self, command: str) -> bool:
        """
        Agent sessions: /session [list | new | switch <id> | delete <id> | help].

        Sessions are the saved agent conversations (see joshu.core.sessions),
        the same ones `joshu sessions`, --resume and /resume use.
        """
        from pathlib import Path

        from joshu.core.sessions import SessionError, delete_session, list_sessions

        show = self.interactive_mode._show_message
        parts = command.split()
        subcommand = parts[1].lower() if len(parts) > 1 else ""
        agent = self.interactive_mode.agent

        if subcommand == "":
            if agent is None:
                show("No agent session yet; it starts with your first request.")
            else:
                show(f"Current session: {agent.session_id}")
            return True

        if subcommand == "help":
            show(
                "Session commands:\n"
                "  /session              - Show the current session\n"
                "  /session list         - Saved sessions in this directory\n"
                "  /session new          - Start a new conversation (also /reset, /new-session)\n"
                "  /session switch <id>  - Continue a saved session (also /resume <id>)\n"
                "  /session delete <id>  - Delete a saved session\n"
                "An id prefix is enough."
            )
            return True

        if subcommand == "list":
            infos = list_sessions(Path.cwd(), limit=20)
            if not infos:
                show("No saved sessions in this directory.")
                return True
            current = agent.session_id if agent is not None else None
            lines = ["Saved sessions (newest first):"]
            for info in infos:
                marker = "*" if info.id == current else " "
                updated = info.updated_at.replace("T", " ")
                lines.append(
                    f" {marker} {info.id}  {updated}  {info.message_count:>3} msgs  "
                    f"{info.title[:60]}"
                )
            show("\n".join(lines))
            return True

        if subcommand in ("new", "end"):
            if agent is not None:
                agent.reset()
                show(f"New session: {agent.session_id}")
            else:
                show("A new session starts with your next request.")
            return True

        if subcommand == "switch":
            if len(parts) < 3:
                show("Usage: /session switch <id>   (see /session list)")
                return True
            self.interactive_mode.resume_session(parts[2])
            return True

        if subcommand == "delete":
            if len(parts) < 3:
                show("Usage: /session delete <id>   (see /session list)")
                return True
            if agent is not None and agent.session_id.startswith(parts[2]):
                show("That is the current session; start a new one first (/session new).")
                return True
            try:
                deleted = delete_session(parts[2])
            except SessionError as e:
                show(str(e))
                return True
            show(f"Deleted session {deleted}")
            return True

        show(f"Unknown session command: {subcommand} (see /session help)")
        return True

    def cmd_resume(self, arg: str = "") -> bool:
        return self.handle_resume_command(f"/resume {arg}".strip())

    def handle_resume_command(self, command: str) -> bool:
        """
        /resume lists recent sessions here; /resume <id> continues one;
        /resume <words> lists the sessions that mention them.
        """
        from pathlib import Path

        from joshu.core.sessions import SessionError, list_sessions, load_session

        parts = command.split(maxsplit=1)
        if len(parts) == 2:
            argument = parts[1].strip()
            if _looks_like_id(argument):
                try:
                    load_session(argument)
                except SessionError as e:
                    if "several" in str(e):
                        self.interactive_mode._show_message(str(e))
                        return True
                else:
                    self.interactive_mode.resume_session(argument)
                    return True
            return self._search_sessions(argument)

        infos = list_sessions(Path.cwd(), limit=10)
        if not infos:
            self.interactive_mode._show_message("No saved sessions in this directory.")
            return True
        lines = ["Recent sessions (resume with /resume <id>):"]
        for info in infos:
            updated = info.updated_at.replace("T", " ")
            lines.append(f"  {info.id}  {updated}  {info.message_count:>3} msgs  {info.title[:60]}")
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def _search_sessions(self, query: str) -> bool:
        """/resume <words>: sessions mentioning them, here first, else everywhere."""
        from pathlib import Path

        from joshu.core.sessions import search_sessions

        found = search_sessions(query, Path.cwd(), limit=10)
        everywhere = not found
        if everywhere:
            found = search_sessions(query, None, limit=10)
        if not found:
            self.interactive_mode._show_message(f"No saved session mentions '{query}'.")
            return True
        where = "in any directory" if everywhere else "here"
        lines = [f"Sessions mentioning '{query}' {where} (resume with /resume <id>):"]
        for match in found:
            info = match.info
            updated = info.updated_at.replace("T", " ")[:16]
            lines.append(f"  {info.id}  {updated}  {info.title[:50]}")
            if everywhere:
                lines.append(f"      {info.cwd}")
            if match.snippet:
                lines.append(f"      {match.snippet}")
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def cmd_rename(self, arg: str = "") -> bool:
        """/rename <title>"""
        title = " ".join(arg.split())
        agent = self.interactive_mode.agent
        if not title:
            _console().print("Usage: /rename <title>")
            return True
        if agent is None:
            _console().print("Nothing to rename yet: send a request first.")
            return True
        agent.title = title[:100]
        if agent.persist and len(agent.messages) > 1:
            agent._save()
        _console().print(f"Renamed this conversation to: {agent.title}")
        return True

    def cmd_fork(self, arg: str = "") -> bool:
        """/fork: continue in a copy; the original stays saved."""
        agent = self.interactive_mode.agent
        if agent is None or len(agent.messages) <= 1:
            _console().print("Nothing to fork yet: send a request first.")
            return True
        original = agent.fork()
        _console().print(
            f"Forked: you're now in {agent.session_id}. The original ({original}) is saved; "
            f"go back with /resume {original}."
        )
        return True

    def cmd_clear(self, arg: str = "") -> bool:
        return self.handle_session_command("/session new")

    def cmd_compact(self, arg: str = "") -> bool:
        return self.handle_compact_command(f"/compact {arg}".strip())

    def handle_compact_command(self, command: str) -> bool:
        """/compact [focus]: summarize the conversation now to free context."""
        from joshu.core.llm_client import LLMError

        agent = self.interactive_mode.agent
        if agent is None:
            self.interactive_mode._show_message("Nothing to compact yet.")
            return True
        focus = command[len("/compact") :].strip()
        try:
            result = agent.compact(focus)
        except LLMError as e:
            self.interactive_mode._show_message(f"Model error: {e}")
            return True
        if result is None:
            self.interactive_mode._show_message("Nothing to compact yet.")
        else:
            before, after = result
            self.interactive_mode._show_message(
                f"Compacted the conversation: ~{before:,} -> ~{after:,} tokens."
            )
        return True

    def cmd_rewind(self, arg: str = "") -> bool:
        return self.handle_rewind_command(f"/rewind {arg}".strip())

    def handle_rewind_command(self, command: str) -> bool:
        """/rewind [n]: drop the last n requests and restore the files they changed."""
        from joshu.ui.interactive import commands as commands_module

        agent = self.interactive_mode.agent
        arg = command[len("/rewind") :].strip()
        if not arg:
            # In a terminal, pick how far back; otherwise the last request
            requests = agent.requests() if agent is not None else []
            if not requests:
                self.interactive_mode._show_message("Nothing to rewind.")
                return True
            picked = commands_module.pick_rewind(requests) if commands_module.can_show_menu() else 1
            if not picked:
                return True
            arg = str(picked)
        if not arg.isdigit() or int(arg) < 1:
            self.interactive_mode._show_message("Usage: /rewind [n]  (n requests, default 1)")
            return True
        rewind = agent.rewind(int(arg)) if agent is not None else None
        if rewind is None:
            self.interactive_mode._show_message("Nothing to rewind.")
            return True

        lines = [f"Rewound {len(rewind.prompts)} request(s):"]
        lines += [f"  - {commands_module._shorten(p)}" for p in rewind.prompts]
        if rewind.files:
            lines.append("Restored files:")
            lines += [f"  {agent._display_path(p)}" for p in rewind.files]
        if rewind.restore_point:
            lines.append(
                "The project was restored from its snapshot, shell changes included. "
                f"The state before this rewind is snapshot {rewind.restore_point[:12]}."
            )
        else:
            lines.append("Changes made by shell commands are not undone.")
        self.interactive_mode._show_message("\n".join(lines))
        # Offer the first dropped request for editing and resending
        self.interactive_mode.type_ahead = rewind.prompts[0] if rewind.prompts else ""
        return True

    def cmd_undo(self, arg: str = "") -> bool:
        return self.handle_undo_command()

    def handle_undo_command(self) -> bool:
        """Revert the agent's file edits from its most recent request that edited files."""
        agent = self.interactive_mode.agent
        checkpoint = agent.undo() if agent is not None else None
        if checkpoint is None:
            self.interactive_mode._show_message("Nothing to undo.")
            return True

        lines = [f"Undid file changes for: {checkpoint.prompt}"]
        for path, original in checkpoint.files.items():
            action = "deleted (was created)" if original is None else "restored"
            lines.append(f"  {agent._display_path(path)} - {action}")
        lines.append("Changes made by shell commands are not undone.")
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def cmd_cost(self, arg: str = "") -> bool:
        return self.handle_cost_command()

    def handle_cost_command(self) -> bool:
        """Tokens and cost of the current agent conversation."""
        from joshu.core.costs import format_cost

        agent = self.interactive_mode.agent
        if agent is None:
            self.interactive_mode._show_message("No agent conversation yet.")
            return True
        usage = agent.usage
        self.interactive_mode._show_message(
            f"Session {agent.session_id} ({getattr(agent.client, 'model', '?')}):\n"
            f"  input tokens:  {usage['prompt_tokens']:,}"
            f" ({usage.get('cached_tokens', 0):,} from cache)\n"
            f"  output tokens: {usage['completion_tokens']:,}\n"
            f"  cost:          {format_cost(agent.cost)}"
        )
        return True

    def cmd_context(self, arg: str = "") -> bool:
        from joshu.core.compaction import estimate_tokens

        agent = self.interactive_mode.agent
        console = _console()
        theme = current_theme()
        if agent is None:
            console.print("No conversation yet.")
            return True

        window = int(agent.context_window or 128000)
        system = estimate_tokens(agent.messages[:1])
        tools = len(json.dumps(agent.request_tools())) // 4
        conversation = estimate_tokens(agent.messages[1:])
        used = system + tools + conversation
        threshold = int(window * agent.compact_threshold)

        cells = 40
        parts = [(system, theme.secondary), (tools, theme.plan), (conversation, theme.accent)]
        bar = Text()
        filled = 0
        for tokens, color in parts:
            count = min(cells - filled, round(cells * tokens / window))
            bar.append("█" * count, style=style(color))
            filled += count
        bar.append("░" * (cells - filled), style="dim")

        console.print(
            Text.assemble(
                ("Context  ", "bold"), bar, f"  {used:,} / {window:,} tokens ({used / window:.0%})"
            )
        )
        table = Table.grid(padding=(0, 2))
        table.add_column(no_wrap=True)
        table.add_column(justify="right")
        table.add_row(Text("█ System prompt", style=style(theme.secondary)), f"{system:,}")
        table.add_row(Text("█ Tools", style=style(theme.plan)), f"{tools:,}")
        table.add_row(Text("█ Conversation", style=style(theme.accent)), f"{conversation:,}")
        table.add_row(Text("░ Free", style="dim"), f"{max(0, window - used):,}")
        console.print(table)
        console.print(
            Text(
                f"Compacts automatically at {threshold:,} tokens; /compact to do it now.",
                style="dim",
            )
        )
        return True

    def cmd_todos(self, arg: str = "") -> bool:
        agent = self.interactive_mode.agent
        todos = _latest_todos(agent.messages) if agent is not None else None
        console = _console()
        if not todos:
            console.print("No todos in this conversation.")
            return True
        for todo in todos:
            status = todo.get("status", "pending")
            text = str(todo.get("description", ""))
            if status in ("completed", "cancelled"):
                console.print(Text(f"  ☒ {text}", style="dim strike"))
            elif status == "in_progress":
                console.print(Text(f"  ☐ {text}", style="bold"))
            else:
                console.print(f"  ☐ {text}", highlight=False)
        return True

    def cmd_export(self, arg: str = "") -> bool:
        agent = self.interactive_mode.agent
        console = _console()
        if agent is None or len(agent.messages) <= 1:
            console.print("Nothing to export yet.")
            return True
        name = arg.strip() or f"joshu-conversation-{datetime.now():%Y%m%d-%H%M%S}.md"
        path = Path(name).expanduser()
        if not path.suffix:
            path = path.with_suffix(".md")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(conversation_markdown(agent.messages), encoding="utf-8")
        except OSError as e:
            console.print(f"Could not write {path}: {e}")
            return True
        console.print(f"Saved the conversation to {path}", highlight=False)
        return True

    def cmd_copy(self, arg: str = "") -> bool:
        """/copy: the last reply to the clipboard."""
        from joshu.ui.clipboard import copy_text

        agent = self.interactive_mode.agent
        reply = agent.last_reply() if agent is not None else ""
        if not reply:
            _console().print("No reply to copy yet.")
            return True
        how = copy_text(reply)
        where = "through the terminal (OSC 52)" if how == "terminal" else "to the clipboard"
        _console().print(f"Copied the last reply ({len(reply):,} characters) {where}.")
        return True

    def cmd_paste(self, arg: str = "") -> bool:
        from joshu.ui.clipboard import (
            ClipboardError,
            grab_clipboard_image,
            image_reference,
        )

        console = _console()
        try:
            path = grab_clipboard_image()
        except ClipboardError as e:
            console.print(str(e), highlight=False)
            return True
        if path is None:
            console.print("No image in the clipboard.")
            return True
        mode = self.interactive_mode
        pending = getattr(mode, "type_ahead", "") or ""
        mode.type_ahead = image_reference(path) + pending
        console.print(f"Attached {path.name}; add your request and press Enter.", highlight=False)
        return True

    def cmd_history(self, arg: str = "") -> bool:
        if arg == "clear":
            self.interactive_mode.prompt_history.clear()
            self.interactive_mode.command_history = []
            self.interactive_mode._show_message("Input history cleared.")
        else:
            self.display_history()
        return True

    def display_history(self):
        """Display command history."""
        history_strings = self.interactive_mode.prompt_history.load_history_strings()

        if not history_strings:
            self.interactive_mode._show_message("No command history")
            return

        self.interactive_mode._show_message("Command History:")
        for i, cmd in enumerate(history_strings[-20:], 1):
            self.interactive_mode._show_message(f"{i}: {cmd}")

    def cmd_memory(self, arg: str = "") -> bool:
        return self.handle_memory_command(f"/memory {arg}".strip())

    def handle_memory_command(self, command: str) -> bool:
        """Handle memory commands: saved memories, then semantic memory."""
        parts = command.split()
        if len(parts) == 1 or parts[1] in ("list", "forget", "add", "remember"):
            return self.handle_auto_memory_command(command)
        if not self.context_provider:
            self.interactive_mode._show_message("❌ Context provider not available.")
            return True

        if not hasattr(self.context_provider, "semantic_memory"):
            self.interactive_mode._show_message("❌ Semantic memory not available.")
            return True

        semantic_memory = self.context_provider.semantic_memory

        parts = command.split(maxsplit=2)

        if len(parts) == 1:
            self.interactive_mode._show_message("📚 Semantic Memory Commands:")
            self.interactive_mode._show_message("")
            self.interactive_mode._show_message(
                "  /memory status          - Show memory statistics"
            )
            self.interactive_mode._show_message(
                "  /memory search <query>  - Search for similar past conversations"
            )
            self.interactive_mode._show_message(
                "  /memory clear           - Clear all semantic memories"
            )
            self.interactive_mode._show_message("")
            self.interactive_mode._show_message(
                "💡 Semantic memory allows Joshu to recall relevant past conversations"
            )
            self.interactive_mode._show_message("   based on meaning, not just recency.")
            return True

        subcommand = parts[1].lower()

        if subcommand == "status":
            if not semantic_memory.enabled:
                self.interactive_mode._show_message(
                    "⚠️  Semantic memory is disabled (missing dependencies)"
                )
                self.interactive_mode._show_message("💡 Install with: pip install 'joshu[use]'")
                return True

            count = semantic_memory.count()
            self.interactive_mode._show_message("📊 Semantic Memory Status:")
            self.interactive_mode._show_message("")
            self.interactive_mode._show_message("  Status: ✅ Enabled")
            self.interactive_mode._show_message(f"  Total memories: {count}")
            self.interactive_mode._show_message("  Embedding model: all-MiniLM-L6-v2")
            self.interactive_mode._show_message("  Storage: ChromaDB (persistent)")
            self.interactive_mode._show_message("")

            if hasattr(self.config_manager, "config"):
                config = self.config_manager.config
                threshold = getattr(config, "semantic_memory_similarity_threshold", 0.3)
                max_results = getattr(config, "semantic_memory_max_results", 5)
                min_length = getattr(config, "semantic_memory_min_content_length", 10)

                self.interactive_mode._show_message("  Configuration:")
                self.interactive_mode._show_message(f"    - Similarity threshold: {threshold}")
                self.interactive_mode._show_message(f"    - Max results: {max_results}")
                self.interactive_mode._show_message(f"    - Min content length: {min_length}")

            return True

        elif subcommand == "search":
            if not semantic_memory.enabled:
                self.interactive_mode._show_message(
                    "⚠️  Semantic memory is disabled (missing dependencies)"
                )
                return True

            if len(parts) < 3:
                self.interactive_mode._show_message("❌ Usage: /memory search <query>")
                self.interactive_mode._show_message(
                    "💡 Example: /memory search python machine learning"
                )
                return True

            query = parts[2]

            max_results = 5
            min_score = 0.3
            if hasattr(self.config_manager, "config"):
                config = self.config_manager.config
                max_results = getattr(config, "semantic_memory_max_results", 5)
                min_score = getattr(config, "semantic_memory_similarity_threshold", 0.3)

            results = semantic_memory.search(query=query, limit=max_results, min_score=min_score)

            if not results:
                self.interactive_mode._show_message(f"🔍 No relevant memories found for: '{query}'")
                self.interactive_mode._show_message(
                    "💡 Try a different query or lower the similarity threshold"
                )
                return True

            self.interactive_mode._show_message(
                f"🔍 Found {len(results)} relevant memories for: '{query}'"
            )
            self.interactive_mode._show_message("")

            for i, entry in enumerate(results, 1):
                from datetime import datetime

                timestamp_str = "Unknown"
                if entry.timestamp:
                    try:
                        dt = datetime.fromtimestamp(entry.timestamp)
                        timestamp_str = dt.strftime("%Y-%m-%d %H:%M:%S")
                    except Exception:
                        pass

                session_info = ""
                if entry.session_id:
                    session_info = f" [Session: {entry.session_id[:8]}...]"

                self.interactive_mode._show_message(
                    f"{i}. [{entry.role.upper()}]{session_info} @ {timestamp_str}"
                )

                content = entry.content
                if len(content) > 200:
                    content = content[:197] + "..."

                self.interactive_mode._show_message(f"   {content}")
                self.interactive_mode._show_message("")

            return True

        elif subcommand == "clear":
            if not semantic_memory.enabled:
                self.interactive_mode._show_message(
                    "⚠️  Semantic memory is disabled (missing dependencies)"
                )
                return True

            count = semantic_memory.count()

            if count == 0:
                self.interactive_mode._show_message("ℹ️  No memories to clear.")
                return True

            success = semantic_memory.clear()

            if success:
                self.interactive_mode._show_message(f"✅ Cleared {count} semantic memories.")
                self.interactive_mode._show_message(
                    "💡 New conversations will continue to be stored automatically."
                )
            else:
                self.interactive_mode._show_message("❌ Failed to clear semantic memories.")

            return True

        else:
            self.interactive_mode._show_message(f"❌ Unknown memory command: {subcommand}")
            self.interactive_mode._show_message("💡 Available commands: status, search, clear")
            self.interactive_mode._show_message("💡 Type '/memory' for detailed information")
            return True

    def handle_auto_memory_command(self, command: str) -> bool:
        """/memory [list] and /memory forget <name> [user]: the agent's saved memories."""
        from joshu.core.auto_memory import delete_memory, list_memories, memory_dir

        parts = command.split()
        if len(parts) >= 2 and parts[1] in ("add", "remember"):
            return self._add_memory(parts[2:])
        if len(parts) >= 3 and parts[1] == "forget":
            scope = "user" if len(parts) > 3 and parts[3] == "user" else "project"
            if delete_memory(parts[2], scope):
                self.interactive_mode._show_message(f"Forgot {scope} memory '{parts[2]}'.")
            else:
                self.interactive_mode._show_message(f"No {scope} memory named '{parts[2]}'.")
            return True

        lines = []
        for scope, title in (("project", "Project memory"), ("user", "User memory")):
            memories = list_memories(scope)
            lines.append(f"{title} ({memory_dir(scope)}):")
            if not memories:
                lines.append("  (none)")
            for m in memories:
                lines.append(f"  {m.name:<24} [{m.type}] {m.description}")
        lines += [
            "",
            "The agent saves these as it learns; edit the files directly or:",
            "  /memory add <text> [--user]   - Save a memory (--user: for every project)",
            "  /memory forget <name> [user]  - Delete a memory",
            "  /memory status | search <q> | clear - Semantic memory of past conversations",
        ]
        self.interactive_mode._show_message("\n".join(lines))
        return True

    def _add_memory(self, words: List[str]) -> bool:
        """/memory add <text> [--user]: save something for the agent to remember."""
        import re

        from joshu.core.auto_memory import MemoryInputError, save_memory

        scope = "user" if {"--user", "-u"} & set(words) else "project"
        text = " ".join(w for w in words if w not in ("--user", "-u")).strip()
        if not text:
            self.interactive_mode._show_message("Usage: /memory add <text> [--user]")
            return True
        slug = "-".join(re.findall(r"[a-z0-9]+", text.lower())[:6])[:48].strip("-") or "note"
        try:
            memory = save_memory(
                slug,
                text[:120],
                text,
                type="user" if scope == "user" else "project",
                scope=scope,
            )
        except MemoryInputError as e:
            self.interactive_mode._show_message(f"Could not save: {e}")
            return True
        agent = self.interactive_mode.agent
        if agent is not None:
            agent.refresh_system_prompt()
        self.interactive_mode._show_message(f"Saved {scope} memory '{memory.name}'.")
        return True


def _latest_todos(messages: List[Dict[str, Any]]) -> Optional[List[Dict[str, Any]]]:
    for message in reversed(messages):
        for call in reversed(message.get("tool_calls") or []):
            function = call.get("function") or {}
            if function.get("name") == "write_todos":
                try:
                    todos = json.loads(function.get("arguments") or "{}").get("todos")
                except (ValueError, AttributeError):
                    continue
                if isinstance(todos, list):
                    return [t for t in todos if isinstance(t, dict)]
    return None


def conversation_markdown(messages: List[Dict[str, Any]]) -> str:
    """A readable Markdown transcript: requests, replies and the tools used."""
    from joshu.core.images import message_text

    lines = [f"# Joshu conversation ({datetime.now():%Y-%m-%d %H:%M})", ""]
    for message in messages[1:]:
        role = message.get("role")
        text = message_text(message.get("content")).strip()
        if role == "user" and text:
            lines += ["## You", "", text, ""]
        elif role == "assistant":
            if text:
                lines += ["## Joshu", "", text, ""]
            for call in message.get("tool_calls") or []:
                function = call.get("function") or {}
                arguments = function.get("arguments") or ""
                try:
                    parsed = json.loads(arguments)
                    shown = next(iter(parsed.values())) if len(parsed) == 1 else arguments
                except (ValueError, AttributeError, StopIteration):
                    shown = arguments
                shown = " ".join(str(shown).split())
                if len(shown) > 120:
                    shown = shown[:117] + "..."
                lines.append(f"- `{function.get('name')}` {shown}")
            if message.get("tool_calls"):
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"
