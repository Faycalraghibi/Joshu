"""
Shared filesystem primitives: atomic JSON writes and path-containment guards.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional


def _is_posix() -> bool:
    return os.name != "nt"


def _write_temp_file(tmp: Path, payload: str, *, mode: Optional[int], fsync: bool) -> None:
    """Write `payload` to `tmp`, enforcing `mode` atomically on POSIX when given."""
    if mode is not None and _is_posix():
        tmp.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        fd = os.open(tmp, flags, mode)
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
    else:
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass


def atomic_write_json(
    path: Path,
    data: Any,
    *,
    indent: Optional[int] = 2,
    retries: int = 5,
    ensure_ascii: bool = False,
    retry_delay: float = 0.02,
    mode: Optional[int] = None,
    fsync: bool = False,
) -> None:
    """
    Write `data` as UTF-8 JSON to `path` atomically.

    Writes to a unique per-process/per-thread temporary file in the same
    directory and swaps it into place with `os.replace`, retrying on
    `PermissionError` (which Windows raises briefly while another process reads
    the target file).

    When `mode` is provided on POSIX (`os.name != "nt"`), the temporary file is
    created with `os.open(..., O_WRONLY | O_CREAT | O_EXCL, mode)` so sensitive
    files (such as OAuth tokens) are never world-readable before replacement.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.parent / f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    payload = json.dumps(data, ensure_ascii=ensure_ascii, indent=indent)
    attempts = max(1, retries)
    try:
        _write_temp_file(tmp, payload, mode=mode, fsync=fsync)
        for attempt in range(attempts):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt == attempts - 1:
                    raise
                time.sleep(retry_delay)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def is_within_dir(path: Path, root: Path) -> bool:
    """Return True when `path` resolves to `root` itself or inside `root`."""
    try:
        resolved_root = Path(root).resolve(strict=False)
        resolved_path = Path(path).resolve(strict=False)
        return resolved_path.is_relative_to(resolved_root)
    except (OSError, ValueError):
        return False


def ignore_unsafe_entries(
    root: Path, *, ignore_names: Iterable[str] = (".git",)
) -> Callable[[str, List[str]], List[str]]:
    """
    `shutil.copytree` ignore callback skipping `ignore_names` and any symlink
    or Windows junction whose target resolves outside `root`.
    """
    resolved_root = Path(root).resolve(strict=False)
    ignored = set(ignore_names)

    def _ignore(directory: str, names: List[str]) -> List[str]:
        skipped: List[str] = []
        dir_path = Path(directory)
        for name in names:
            if name in ignored:
                skipped.append(name)
                continue
            entry = dir_path / name
            is_link = entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction())
            if is_link and not is_within_dir(entry, resolved_root):
                skipped.append(name)
        return skipped

    return _ignore
