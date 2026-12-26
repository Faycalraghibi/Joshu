"""`joshu skills` and `/skills`: list, add and remove agent skills."""

from __future__ import annotations

import sys
from typing import Any, Callable, List, Optional

import typer
from rich.console import Console

skills_app = typer.Typer(help="List, add and remove agent skills.", no_args_is_help=False)
console = Console()


def pick_skills(names: List[str]) -> List[str]:
    """Menu for a source with several skills: one of them, or all."""
    from joshu.ui.menu import MenuUnavailable, menu

    options = [((name,), name) for name in names] + [(tuple(names), f"All {len(names)} skills")]
    options.append(((), "Cancel"))
    try:
        return list(menu("Which skill should be installed?", options, cancel=()))
    except (EOFError, KeyboardInterrupt, MenuUnavailable):
        return []


class SkillCommands:
    """Shared skill list/add/remove logic for both `joshu skills` and `/skills`."""

    def __init__(
        self,
        show: Callable[[str], Any],
        *,
        show_error: Optional[Callable[[str], Any]] = None,
        pick: Optional[Callable[[List[str]], List[str]]] = None,
        slash_style: bool = False,
    ) -> None:
        self.show = show
        self.show_error = show_error or show
        self.pick = pick
        self.slash_style = slash_style

    def list(self) -> bool:
        from joshu.core.skills import discover_skills, skill_dirs

        skills = discover_skills()
        if not skills:
            if self.slash_style:
                dirs = ", ".join(str(d) for d, _ in skill_dirs())
                self.show(
                    f"No skills. Add <name>/SKILL.md (with a name and description) to one of: {dirs}"
                )
            else:
                self.show("No skills. Add one with: joshu skills add <owner/repo> --skill <name>")
            return True
        if self.slash_style:
            lines = ["Skills (the agent loads one when a task matches; /<name> runs it):"]
            for name, skill in sorted(skills.items()):
                scope = skill.scope if skill.model_invocable else f"{skill.scope}, /{name} only"
                lines.append(f"  /{name:<16} {skill.description}  [{scope}]")
            self.show("\n".join(lines))
        else:
            for name, skill in sorted(skills.items()):
                scope = skill.scope if skill.model_invocable else f"{skill.scope}, /{name} only"
                self.show(f"[bold]{name}[/bold]  {skill.description}  [dim]\\[{scope}][/dim]")
        return True

    def add_request(self, request: Any) -> bool:
        """Install skills from an `AddRequest`. Returns True when installed cleanly."""
        from joshu.core.skill_install import SkillInstallError, describe, install_skills

        self.show(f"Fetching skills from {request.source}...")
        try:
            result = install_skills(request, pick=self.pick)
        except SkillInstallError as e:
            self.show_error(str(e))
            return False
        self.show(describe(result, request))
        return not bool(result.available)

    def add_text(self, text: str) -> bool:
        """Parse and run `/skills add <text>`. Returns True when installed cleanly."""
        from joshu.core.skill_install import SkillInstallError, parse_add_command

        try:
            request = parse_add_command(text)
        except SkillInstallError as e:
            self.show_error(str(e))
            return False
        return self.add_request(request)

    def remove(self, name: str, *, global_: bool = False) -> bool:
        """Remove an installed skill. Returns True on success."""
        from joshu.core.skill_install import SkillInstallError, remove_skill

        try:
            path = remove_skill(name, global_=global_)
        except SkillInstallError as e:
            self.show_error(str(e))
            return False
        self.show(f"Removed skill '{name}' ({path})")
        return True


def _cli_commands(*, pick: Optional[Callable[[List[str]], List[str]]] = None) -> SkillCommands:
    return SkillCommands(
        lambda msg: console.print(msg, highlight=False),
        show_error=lambda msg: console.print(f"[red]{msg}[/red]", highlight=False),
        pick=pick,
    )


@skills_app.callback(invoke_without_command=True)
def skills_main(ctx: typer.Context) -> None:
    """List the skills Joshu can use here."""
    if ctx.invoked_subcommand is None:
        list_skills()


@skills_app.command("list")
def list_skills() -> None:
    """List the skills Joshu can use here."""
    SkillCommands(console.print).list()


@skills_app.command("add")
def add(
    source: str = typer.Argument(
        ..., help="owner/repo, a repository URL, or a local directory (as for `npx skills add`)"
    ),
    skill: Optional[List[str]] = typer.Option(
        None, "--skill", "-s", help="Skill to install from the source (repeatable)"
    ),
    global_: bool = typer.Option(
        False, "--global", "-g", help="Install for your user (~/.joshu/skills), not the project"
    ),
    all_skills: bool = typer.Option(False, "--all", help="Install every skill in the source"),
) -> None:
    """Download skills and install them where Joshu finds them."""
    from joshu.core.skill_install import AddRequest

    request = AddRequest(
        source=source, skills=list(skill or []), global_=global_, all_skills=all_skills
    )
    if "@" in source and not source.startswith(("git@", "http")) and not request.skills:
        request.source, _, name = source.rpartition("@")
        request.skills.append(name)
    pick = pick_skills if (sys.stdin.isatty() and sys.stdout.isatty()) else None
    if not _cli_commands(pick=pick).add_request(request):
        raise typer.Exit(1)


@skills_app.command("remove")
def remove(
    name: str = typer.Argument(..., help="Skill to remove"),
    global_: bool = typer.Option(False, "--global", "-g", help="Remove a user skill"),
) -> None:
    """Remove an installed skill."""
    if not _cli_commands().remove(name, global_=global_):
        raise typer.Exit(1)
