from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from typing import Dict, List

from joshu.tools.system_info import get_system_info

# Patterns for dangerous operations (Unix/Linux/macOS)
UNIX_DANGEROUS_PATTERNS: List[Dict[str, str]] = [
    {
        "pattern": r"rm\s+-rf\s+/",
        "reason": "DANGER: This command will delete your entire system",
        "alternative": "rm -i *.tmp  # Delete files interactively",
    },
    {
        "pattern": r"rm\s+-r.*\s+/home",
        "reason": "DANGER: This command could delete important user files",
        "alternative": "rm -i *.tmp  # Delete files interactively in current directory",
    },
    {
        "pattern": r"rm\s+-rf.*\$(HOME|USER)",
        "reason": "DANGER: This command could delete your home directory",
        "alternative": "rm -i *.tmp  # Delete files interactively",
    },
    {
        "pattern": r"rm\s+-(rf|r).*\s+/$",
        "reason": "DANGER: This command will delete your entire system",
        "alternative": "rm -i *.tmp  # Delete files interactively",
    },
    {
        "pattern": r"rm\s+-(rf|r).*\s+/home/.*$",
        "reason": "DANGER: This command could delete important user files",
        "alternative": "rm -i *.tmp  # Delete files interactively in current directory",
    },
    {
        "pattern": r"mkfs\.",
        "reason": "DANGER: This command will format a disk, destroying all data",
        "alternative": "Use disk management tools with proper precautions",
    },
    {
        "pattern": r"dd\s+if=/dev/(zero|random)",
        "reason": "DANGER: This command will overwrite data on disk",
        "alternative": "Use file shredding tools with confirmation",
    },
    {
        "pattern": r":\(\){:|\:&};:",
        "reason": "DANGER: This is a fork bomb that will crash your system",
        "alternative": "Do not run this command - it will crash your system",
    },
]

# Patterns for dangerous operations (Windows)
WINDOWS_DANGEROUS_PATTERNS: List[Dict[str, str]] = [
    {
        "pattern": r"del\s+(/s\s+|/q\s+)*[A-Za-z]:[/\\]",
        "reason": "DANGER: This command will delete all files on a drive",
        "alternative": "del *.tmp  # Delete specific files only",
    },
    {
        "pattern": r"(rd|rmdir)\s+(/s\s+|/q\s+)+[A-Za-z]:[/\\]",
        "reason": "DANGER: This command will delete your entire drive",
        "alternative": "rd /s /q .\\temp  # Delete specific directories only",
    },
    {
        "pattern": r"deltree\s+(/y\s+)*[A-Za-z]:[/\\]",
        "reason": "DANGER: This command will delete an entire drive",
        "alternative": "Use specific file patterns instead of drive-wide operations",
    },
    {
        "pattern": r"format\s+[A-Za-z]:",
        "reason": "DANGER: This command will format a drive, destroying all data",
        "alternative": "Use disk management tools with proper precautions",
    },
    {
        "pattern": r"cipher\s+/w:[A-Za-z]:[/\\]",
        "reason": "DANGER: This command will overwrite free space on a drive",
        "alternative": "Use file shredding tools with confirmation",
    },
]


# ---------------------------------------------------------------- program parsing
#
# A command is checked by the programs it runs, found in every part of it: the
# parts between ; && || | & and newlines, inside $(...) and backticks, and the
# command given to another shell (bash -c, cmd /c, powershell -Command). A
# program is named without its directory or .exe, so /bin/rm and rm.exe are rm.

# Splits a command into the parts that run separately (quotes are not
# considered, so a separator inside quotes only makes the check stricter)
_SEPARATORS = re.compile(r"\|\||&&|;|\||&|\n|\$\(|\)|`")
# Words that run the next word as the program
_WRAPPERS = {"sudo", "doas", "env", "command", "builtin", "exec", "nohup", "time", "nice", "xargs"}
PROGRAM_SUFFIXES: tuple[str, ...] = (".exe", ".cmd", ".bat", ".com")
POSIX_SHELLS: frozenset[str] = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})
POWERSHELL_PROGRAMS: frozenset[str] = frozenset({"powershell", "pwsh"})
CODE_INTERPRETERS: frozenset[str] = frozenset(
    {"python", "python3", "py", "node", "perl", "ruby", "deno", "bun", "php"}
)
PACKAGE_RUNNERS: frozenset[str] = frozenset({"npx", "uvx", "pipx"})
SHELL_INTERPRETERS: frozenset[str] = (
    POSIX_SHELLS | POWERSHELL_PROGRAMS | frozenset({"cmd"}) | CODE_INTERPRETERS | PACKAGE_RUNNERS
)
_SHELLS = POSIX_SHELLS
_POWERSHELLS = POWERSHELL_PROGRAMS
_INTERPRETERS = CODE_INTERPRETERS
_DOWNLOADERS = {"curl", "wget", "iwr", "irm", "invoke-webrequest", "invoke-restmethod"}
# Deletes and other destructive programs on any platform: Windows also runs
# Git Bash, and PowerShell has rm and del as aliases
DESTRUCTIVE_PROGRAMS = {
    "rm",
    "rmdir",
    "rd",
    "del",
    "erase",
    "deltree",
    "unlink",
    "remove-item",
    "ri",
    "shred",
    "wipe",
    "sdelete",
    "dd",
    "mkfs",
    "format",
    "diskpart",
    "cipher",
    "takeown",
    "icacls",
    "shutdown",
    "reboot",
    "halt",
    "poweroff",
    "restart",
    "taskkill",
    ":(){:|:&};:",
}
# Inline code (python -c, node -e) that deletes files
_CODE_DELETES = re.compile(
    r"rmtree|os\.remove|os\.unlink|os\.rmdir|\.unlink\(|rmSync|rmdirSync|unlinkSync"
    r"|fs\.rm\b|File\.delete|FileUtils\.rm"
)


def command_parts(command: str) -> List[str]:
    """The parts of a command that run separately ("a && b | c" -> a, b, c)."""
    return [part.strip() for part in _SEPARATORS.split(command) if part.strip()]


def _words(part: str) -> List[str]:
    # Backslashes in Windows paths would be read as escapes; keep escaped quotes
    text = re.sub(r"\\(?![\"'\\])", "/", part)
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def program_name(word: str, *, suffixes: tuple[str, ...] = PROGRAM_SUFFIXES) -> str:
    """Normalize a command word to its lowercase program basename without suffixes."""
    name = re.split(r"[/\\]", word)[-1].lower()
    for suffix in suffixes:
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_shell_interpreter(word: str) -> bool:
    """True when `word` names a shell, script interpreter, or package runner."""
    return program_name(word) in SHELL_INTERPRETERS


_program_name = program_name


def command_programs(command: str, depth: int = 0) -> List[tuple]:
    """(program, arguments) for every program the command runs, nested shells included."""
    found: List[tuple] = []
    for part in _SEPARATORS.split(command):
        words = _words(part)
        while words:
            first = program_name(words[0])
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0]):
                words = words[1:]  # FOO=1 cmd
            elif first in _WRAPPERS:
                words = words[1:]
                while words and (words[0].startswith("-") or "=" in words[0]):
                    words = words[1:]  # sudo -u x, env FOO=1, xargs -0
            else:
                break
        if not words:
            continue
        program, args = program_name(words[0]), words[1:]
        found.append((program, args))
        if depth >= 3:
            continue
        inner = None
        if program in _SHELLS and "-c" in args:
            rest = args[args.index("-c") + 1 :]
            inner = rest[0] if rest else None
        elif program == "cmd":
            flags = [i for i, a in enumerate(args) if a.lower() in ("/c", "/k")]
            if flags:
                inner = " ".join(args[flags[0] + 1 :])
        elif program in _POWERSHELLS:
            flags = [i for i, a in enumerate(args) if a.lower() in ("-command", "-c")]
            if flags:
                inner = " ".join(args[flags[0] + 1 :])
        if inner:
            found.extend(command_programs(inner, depth + 1))
    return found


def _git_reason(args: List[str]) -> str | None:
    # Skip git's own options (-C dir, -c key=value) to find the subcommand
    i = 0
    while i < len(args) and args[i].startswith("-"):
        i += 2 if args[i] in ("-C", "-c") else 1
    if i >= len(args):
        return None
    sub, rest = args[i], args[i + 1 :]
    if sub == "clean" and any(a == "--force" or re.match(r"^-[a-zA-Z]*f", a) for a in rest):
        return "git clean -f deletes untracked files"
    if sub == "reset" and "--hard" in rest:
        return "git reset --hard discards uncommitted changes"
    if sub == "push" and any(
        a in ("-f", "--force", "--force-with-lease") or a.startswith("+") for a in rest
    ):
        return "git push --force overwrites the remote branch"
    if sub == "checkout" and ("--" in rest or "." in rest):
        return "git checkout -- discards uncommitted changes"
    if sub == "restore" and "--staged" not in rest:
        return "git restore discards uncommitted changes"
    if sub == "branch" and "-D" in rest:
        return "git branch -D deletes a branch"
    if sub == "stash" and rest[:1] in (["drop"], ["clear"]):
        return "git stash drop/clear deletes stashed changes"
    return None


def destructive_reasons(command: str) -> List[str]:
    """Why the command can destroy data (empty when nothing was found)."""
    programs = command_programs(command)
    reasons: List[str] = []
    names = [p for p, _ in programs]
    found = sorted({p for p in names if p in DESTRUCTIVE_PROGRAMS or p.startswith("mkfs.")})
    if found:
        reasons.append(f"Command includes potentially destructive operation: {', '.join(found)}")
    for program, args in programs:
        if program == "git":
            reason = _git_reason(args)
            if reason:
                reasons.append(f"Command includes potentially destructive operation: {reason}")
        elif program == "find":
            lowered = [a.lower() for a in args]
            if "-delete" in lowered:
                reasons.append("Command includes potentially destructive operation: find -delete")
            for flag in ("-exec", "-execdir", "-ok"):
                if flag in lowered:
                    target = lowered[lowered.index(flag) + 1 :][:1]
                    if target and program_name(target[0]) in DESTRUCTIVE_PROGRAMS:
                        reasons.append(
                            "Command includes potentially destructive operation: "
                            f"find {flag} {target[0]}"
                        )
    # Inline code is cut apart by the split above (its ; and parentheses), so
    # look at the whole command
    interpreters = sorted({p for p in names if p in _INTERPRETERS})
    if interpreters and _CODE_DELETES.search(command):
        reasons.append(
            "Command includes potentially destructive operation: "
            f"{interpreters[0]} code that deletes files"
        )
    if any(p in _DOWNLOADERS for p in names) and any(
        p in _SHELLS | _POWERSHELLS | _INTERPRETERS | {"iex", "invoke-expression"} for p in names
    ):
        reasons.append("Runs code downloaded from the internet")
    elif any(p in ("iex", "invoke-expression") for p in names):
        reasons.append("Runs code built from a string (Invoke-Expression)")
    return reasons


@dataclass
class SafetyReport:
    safe: bool
    reasons: List[str]
    suggested_alternative: str | None = None
    danger_level: str = "LOW"  # LOW, MEDIUM, HIGH, CRITICAL


def assess_command_safety(command: str, sandbox_mode: bool = False) -> SafetyReport:
    """
    Assess the safety of a command and provide detailed feedback.

    Args:
        command: The command to assess
        sandbox_mode: Whether to run in sandbox mode (blocks all destructive commands)

    Returns:
        SafetyReport with safety assessment and suggestions
    """
    # Detect the current operating system
    system_info = get_system_info()
    is_windows = "Windows" in system_info
    is_unix = not is_windows  # Covers Linux, macOS, and other Unix-like systems

    # Drive-wide patterns depend on the OS; destructive programs don't (see
    # DESTRUCTIVE_PROGRAMS)
    dangerous_patterns = WINDOWS_DANGEROUS_PATTERNS if is_windows else UNIX_DANGEROUS_PATTERNS

    try:
        tokens = shlex.split(command) if command.strip() else []
    except ValueError:
        # Unbalanced quotes ("echo don't", a truncated python -c "..."): the
        # shell decides what they mean, so check the plain words instead of
        # failing the whole request
        tokens = command.split()
    token_set = set(tokens)
    # The programs the command runs: rm in "x;rm y" or "/bin/rm" counts, the
    # word rm in "echo rm" doesn't
    programs = {p for p, _ in command_programs(command)}
    destructive = destructive_reasons(command)
    reasons: List[str] = []
    danger_level = "LOW"
    alternative = None

    # Check for sandbox mode - block all destructive commands
    if sandbox_mode:
        if destructive:
            reasons.append(
                "Sandbox mode: All destructive commands are blocked. To delete a file in "
                "the project, use the delete_file tool."
            )
            danger_level = "CRITICAL"
            safe = False
        else:
            # For non-destructive commands in sandbox mode, still check other safety rules
            safe = True
    else:
        # Normal mode - start with assumption that command is safe
        safe = True

    if destructive and not sandbox_mode:
        reasons.extend(destructive)
        if danger_level == "LOW":
            danger_level = "MEDIUM"
        safe = False

    # Check for dangerous patterns
    for pattern_dict in dangerous_patterns:
        if re.search(pattern_dict["pattern"], command, re.IGNORECASE):
            reasons.append(pattern_dict["reason"])
            if alternative is None:
                alternative = pattern_dict["alternative"]
            # Set danger level based on severity
            if "DANGER" in pattern_dict["reason"]:
                if (
                    "entire system" in pattern_dict["reason"]
                    or "entire drive" in pattern_dict["reason"]
                    or "destroying all data" in pattern_dict["reason"]
                ):
                    danger_level = "CRITICAL"
                elif danger_level != "CRITICAL":
                    danger_level = "HIGH"
            # In sandbox mode, any dangerous pattern makes command unsafe
            if sandbox_mode:
                safe = False

    # Check for sudo usage (Unix/Linux/macOS only)
    if "sudo" in token_set and is_unix:
        reasons.append("Command elevates privileges with sudo.")
        if danger_level == "LOW":
            danger_level = "MEDIUM"
        # In sandbox mode, sudo commands are unsafe
        if sandbox_mode:
            safe = False

    # OS-specific checks
    if is_unix:
        # Check for absolute paths in rm commands (Unix/Linux/macOS)
        if "rm" in programs:
            # Look for paths that start with / but are not in safe directories
            for token in tokens:
                if token.startswith("/") and not token.startswith(("/tmp", "/var/tmp")):
                    # Check if it's targeting system directories
                    if any(
                        sys_dir in token
                        for sys_dir in ["/usr", "/etc", "/var", "/bin", "/sbin", "/lib"]
                    ):
                        reasons.append("DANGER: rm command targeting system directories")
                        danger_level = "HIGH"
                        if alternative is None:
                            alternative = (
                                "rm -i *.tmp  # Delete files interactively in current directory"
                            )
                    elif token == "/":
                        reasons.append("DANGER: rm command targeting root directory")
                        danger_level = "CRITICAL"
                        if alternative is None:
                            alternative = "rm -i *.tmp  # Delete files interactively"
                    else:
                        # General warning for absolute paths
                        if danger_level not in ["CRITICAL", "HIGH"]:
                            danger_level = "MEDIUM"
                            if alternative is None:
                                alternative = (
                                    "rm -i *.tmp  # Delete files interactively in current directory"
                                )
                    # In sandbox mode, rm with absolute paths is unsafe
                    if sandbox_mode:
                        safe = False

        # Check for recursive operations on home directory (Unix/Linux/macOS)
        if ("rm" in programs or "rmdir" in programs) and any(
            flag in token_set for flag in ["-r", "-rf", "-R"]
        ):
            home_dir = os.path.expanduser("~")
            for token in tokens:
                if home_dir in token and token != home_dir:
                    reasons.append("DANGER: Recursive operation on home directory subpath")
                    if danger_level not in ["CRITICAL", "HIGH"]:
                        danger_level = "HIGH"
                    if alternative is None:
                        alternative = "Use specific file patterns instead of recursive operations"
                    # In sandbox mode, recursive operations are unsafe
                    if sandbox_mode:
                        safe = False
    elif is_windows:
        # Check for drive-wide operations (Windows)
        drive_operations = programs & {"del", "rd", "rmdir", "deltree"}
        if drive_operations and any(flag in token_set for flag in ["/s", "/q", "/y"]):
            # Look for drive letters like C:\, D:\, etc.
            for token in tokens:
                if re.match(r"[A-Za-z]:[/\\]", token):
                    reasons.append("DANGER: Command targeting entire drive")
                    danger_level = "CRITICAL"
                    if alternative is None:
                        alternative = "Use specific file patterns instead of drive-wide operations"
                    # In sandbox mode, drive-wide operations are unsafe
                    if sandbox_mode:
                        safe = False

        # Check for format operations (Windows)
        if "format" in programs:
            for token in tokens:
                if re.match(r"[A-Za-z]:", token):
                    reasons.append("DANGER: Format command targeting drive")
                    danger_level = "CRITICAL"
                    if alternative is None:
                        alternative = "Use disk management tools with proper precautions"
                    # In sandbox mode, format operations are unsafe
                    if sandbox_mode:
                        safe = False

    # If command is unsafe for other reasons, mark as unsafe
    if len(reasons) > 0 and not sandbox_mode:
        safe = False

    if not safe and alternative is None and programs & {"rm", "del", "rmdir"}:
        if is_windows:
            alternative = "del *.tmp  # Delete specific files only"
        else:
            alternative = "rm -i *.tmp  # Delete files interactively"

    return SafetyReport(
        safe=safe, reasons=reasons, suggested_alternative=alternative, danger_level=danger_level
    )
