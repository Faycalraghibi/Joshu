"""
TOML-based custom command parsing for Joshu core.

Provides placeholder substitution and parsing of `.toml` custom command files
without executing shell commands directly (shell steps are executed through
the permission-checked runner in `joshu.core.custom_commands`).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Try to import tomllib (Python 3.11+) or fallback to tomli
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        tomllib = None  # type: ignore

# Placeholder pattern for template substitution
PLACEHOLDER_PATTERN = re.compile(r"\{\{(\w+)\}\}")


@dataclass
class TOMLCommand:
    """
    Represents a custom command defined in TOML.

    Attributes:
        name: Command name (from filename)
        description: Human-readable description
        prompt: Prompt template with {{placeholders}}
        shell: Optional shell command template (executed via permission gate)
        args: Argument definitions
        extension_name: Optional parent extension name
        file_path: Path to TOML file
    """

    name: str
    description: str = ""
    prompt: str = ""
    shell: Optional[str] = None
    args: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    extension_name: str = ""
    file_path: Optional[Path] = None

    def substitute(self, values: Dict[str, str]) -> str:
        """
        Substitute placeholders in prompt with provided values.

        Args:
            values: Dict of placeholder names to values

        Returns:
            Substituted prompt string
        """

        def replacer(match: re.Match[str]) -> str:
            key = match.group(1)
            return values.get(key, match.group(0))

        return PLACEHOLDER_PATTERN.sub(replacer, self.prompt)

    def build_prompt(self, args: str = "", values: Optional[Dict[str, str]] = None) -> str:
        """
        Build the prompt with placeholder substitutions.

        Args:
            args: Raw args string to substitute as {{args}}
            values: Additional values for substitution

        Returns:
            Substituted prompt string
        """
        all_values = dict(values) if values else {}
        all_values["args"] = args
        return self.substitute(all_values)


def parse_toml_command(file_path: Path, extension_name: str = "") -> Optional[TOMLCommand]:
    """
    Parse a TOML file into a TOMLCommand.

    Args:
        file_path: Path to .toml file
        extension_name: Optional name of parent extension

    Returns:
        TOMLCommand or None if parsing fails
    """
    if tomllib is None:
        logger.error("TOML library not available. Install 'tomli' for Python < 3.11")
        return None

    try:
        with open(file_path, "rb") as f:
            data = tomllib.load(f)

        # Support either [command] section or top-level keys
        cmd_data = data.get("command", data)
        if not isinstance(cmd_data, dict):
            return None

        name = file_path.stem
        raw_shell = cmd_data.get("shell")
        raw_args = cmd_data.get("args")

        return TOMLCommand(
            name=name,
            description=str(cmd_data.get("description") or ""),
            prompt=str(cmd_data.get("prompt") or ""),
            shell=str(raw_shell) if raw_shell is not None else None,
            args=raw_args if isinstance(raw_args, dict) else {},
            extension_name=extension_name,
            file_path=file_path,
        )

    except Exception as e:
        logger.error(f"Failed to parse TOML command {file_path}: {e}")
        return None
