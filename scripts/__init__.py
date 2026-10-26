"""
Joshu development scripts.

Scripts:
    lint.py - ruff and mypy, as run by CI (see docs/development-automation.md)
"""

from pathlib import Path

SCRIPTS_DIR = Path(__file__).parent
PROJECT_ROOT = SCRIPTS_DIR.parent

__all__ = ["SCRIPTS_DIR", "PROJECT_ROOT"]
