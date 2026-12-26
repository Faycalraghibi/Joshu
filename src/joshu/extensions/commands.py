"""
TOML-Based Custom Commands for Extensions.

Re-exports the core TOML command parser (`joshu.core.toml_commands`) and
provides directory discovery for extension `commands/` folders.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import List

from joshu.core.toml_commands import (
    PLACEHOLDER_PATTERN,
    TOMLCommand,
    parse_toml_command,
)

logger = logging.getLogger(__name__)


def discover_toml_commands(extension_path: Path, extension_name: str = "") -> List[TOMLCommand]:
    """
    Discover all TOML commands in an extension's commands/ directory.

    Args:
        extension_path: Root path of extension
        extension_name: Name of the extension

    Returns:
        List of discovered TOMLCommand objects
    """
    commands_dir = extension_path / "commands"
    if not commands_dir.exists():
        return []

    commands: List[TOMLCommand] = []
    for toml_file in commands_dir.glob("*.toml"):
        cmd = parse_toml_command(toml_file, extension_name)
        if cmd:
            commands.append(cmd)
            logger.debug(f"Discovered TOML command: {cmd.name} from {extension_name}")

    return commands


__all__ = [
    "PLACEHOLDER_PATTERN",
    "TOMLCommand",
    "parse_toml_command",
    "discover_toml_commands",
]
