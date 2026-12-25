"""
Workspace root and path resolution utilities for file and shell tools.

Manages the process-wide workspace root, context-local workspace overrides
(for editing sub-agent worktrees), and extra directories added via `/add-dir`.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Iterator, List, Optional, Union

logger = logging.getLogger(__name__)

# Default workspace root (can be overridden)
_workspace_root: Optional[Path] = None
# The root for the agent running in this context (an editing sub-agent's
# worktree), over the process-wide one
_context_root: ContextVar[Optional[Path]] = ContextVar("joshu_workspace_root", default=None)
# More directories the tools may use (/add-dir), by absolute path
_extra_dirs: List[Path] = []


def add_workspace_dir(path: Union[str, Path]) -> Path:
    """Allow file tools to work in another directory too; returns its resolved path."""
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_dir():
        raise ValueError(f"Not a directory: {path}")
    if resolved not in _extra_dirs:
        _extra_dirs.append(resolved)
    return resolved


def workspace_dirs() -> List[Path]:
    """The workspace root followed by any added directories."""
    return [get_workspace_root(), *_extra_dirs]


def set_workspace_root(root: Union[str, Path]) -> None:
    """Set the workspace root for file operations."""
    global _workspace_root
    _workspace_root = Path(root).resolve()
    logger.info(f"Workspace root set to: {_workspace_root}")


def get_workspace_root() -> Path:
    """Get the current workspace root."""
    override = _context_root.get()
    if override is not None:
        return override
    if _workspace_root is None:
        return Path.cwd()
    return _workspace_root


def context_root() -> Optional[Path]:
    """The workspace root set for this context with `workspace()`, if any."""
    return _context_root.get()


def configured_workspace_root() -> Optional[Path]:
    """The explicitly configured workspace root (context override or process root), or None."""
    override = _context_root.get()
    if override is not None:
        return override
    return _workspace_root


@contextmanager
def workspace(root: Union[str, Path]) -> Iterator[None]:
    """File tools (and shell commands) in this context work in `root`."""
    token = _context_root.set(Path(root).resolve())
    try:
        yield
    finally:
        _context_root.reset(token)


def resolve_path(path: str) -> Path:
    """
    Resolve a path relative to workspace root.

    Args:
        path: Path string (relative or absolute)

    Returns:
        Resolved absolute path within workspace

    Raises:
        ValueError: If path is outside workspace root
    """
    root_dir = get_workspace_root()
    resolved = (root_dir / path).resolve()

    # Security: ensure path is within the workspace (or a directory added with /add-dir)
    for root in (root_dir, *_extra_dirs):
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError:
            continue
    raise ValueError(f"Path '{path}' is outside workspace root")


def matching_root(resolved: Path) -> Optional[Path]:
    """The deepest directory in workspace_dirs() containing `resolved`, or None."""
    matches = [
        r for r in (d.resolve() for d in workspace_dirs()) if resolved == r or r in resolved.parents
    ]
    return max(matches, key=lambda r: len(r.parts)) if matches else None


def relative_to_root(item: Path, root: Optional[Path]) -> str:
    """Format `item` relative to `root`, falling back to `str(item)`."""
    if root is not None:
        try:
            return str(item.relative_to(root))
        except ValueError:
            pass
    return str(item)


# Backward-compatible private aliases
_matching_root = matching_root
_relative_to_root = relative_to_root

__all__ = [
    "_context_root",
    "_extra_dirs",
    "_matching_root",
    "_relative_to_root",
    "_workspace_root",
    "add_workspace_dir",
    "configured_workspace_root",
    "context_root",
    "get_workspace_root",
    "matching_root",
    "relative_to_root",
    "resolve_path",
    "set_workspace_root",
    "workspace",
    "workspace_dirs",
]
