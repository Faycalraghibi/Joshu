"""
Is a newer Joshu released, and how to upgrade this install.

The check asks GitHub for the latest release of Joshu's repository (the
project's Homepage in its package metadata), at most once a day, in the
background; the answer is cached in ~/.joshu/update-check.json and shown when
interactive mode starts. `update_check: false` turns it off.

`joshu update` upgrades the way Joshu was installed: pipx, uv tool or pip, or
says how for a source checkout.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from joshu.core.paths import joshu_home

logger = logging.getLogger(__name__)

PACKAGE = "joshu"
DEFAULT_REPOSITORY = "Faycalraghibi/Joshu"
CHECK_INTERVAL = 24 * 3600
REQUEST_TIMEOUT = 5.0


def current_version() -> str:
    from joshu._version import __version__

    return str(__version__)


def cache_path() -> Path:
    return joshu_home() / "update-check.json"


def repository() -> str:
    """owner/name of the GitHub repository in the package's metadata."""
    try:
        from importlib.metadata import metadata

        for entry in metadata(PACKAGE).get_all("Project-URL") or []:
            match = re.search(r"github\.com/([\w.-]+/[\w.-]+?)(?:\.git)?/?$", entry)
            if match and entry.lower().startswith("homepage"):
                return match.group(1)
    except Exception:
        pass
    return DEFAULT_REPOSITORY


def _version_key(version: str) -> Tuple[Any, ...]:
    try:
        from packaging.version import Version

        return (Version(version),)
    except Exception:
        return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.+-]", version))


def is_newer(latest: str, current: str) -> bool:
    try:
        return _version_key(latest.lstrip("v")) > _version_key(current.lstrip("v"))
    except TypeError:
        return False


def latest_release(timeout: float = REQUEST_TIMEOUT) -> Optional[str]:
    """The newest release's version on GitHub, or None (none yet, offline, rate-limited)."""
    import httpx

    url = f"https://api.github.com/repos/{repository()}/releases/latest"
    try:
        response = httpx.get(
            url, headers={"Accept": "application/vnd.github+json"}, timeout=timeout
        )
    except httpx.HTTPError as e:
        logger.debug(f"Update check failed: {e}")
        return None
    if response.status_code != 200:
        return None
    try:
        tag = str(response.json().get("tag_name") or "")
    except ValueError:
        return None
    return tag.lstrip("v") or None


def _read_cache() -> Dict[str, Any]:
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def check_for_update(force: bool = False) -> Optional[str]:
    """The newer version available, asking GitHub when the cache is a day old (or `force`)."""
    cache = _read_cache()
    due = force or time.time() - float(cache.get("checked_at", 0) or 0) >= CHECK_INTERVAL
    if due:
        latest = latest_release()
        cache = {"checked_at": time.time(), "latest": latest or cache.get("latest")}
        try:
            cache_path().parent.mkdir(parents=True, exist_ok=True)
            cache_path().write_text(json.dumps(cache), encoding="utf-8")
        except OSError:
            pass
    latest = cache.get("latest")
    return latest if latest and is_newer(str(latest), current_version()) else None


def checks_enabled() -> bool:
    from joshu.core.config import get_config_manager

    return bool(get_config_manager().get("update_check", True))


def update_notice() -> Optional[str]:
    """A line about a newer version, from the cache only (no network)."""
    if not checks_enabled():
        return None
    latest = _read_cache().get("latest")
    if latest and is_newer(str(latest), current_version()):
        return f"Joshu {latest} is available (you have {current_version()}): run `joshu update`"
    return None


def check_in_background() -> Optional[threading.Thread]:
    """Refresh the cache in a daemon thread when it is due; None when off or not due."""
    if not checks_enabled():
        return None
    if time.time() - float(_read_cache().get("checked_at", 0) or 0) < CHECK_INTERVAL:
        return None
    thread = threading.Thread(target=check_for_update, name="joshu-update-check", daemon=True)
    thread.start()
    return thread


def install_kind() -> str:
    """How this Joshu was installed: editable, pipx, uv or pip."""
    try:
        from importlib.metadata import distribution

        direct = distribution(PACKAGE).read_text("direct_url.json")
        if direct and json.loads(direct).get("dir_info", {}).get("editable"):
            return "editable"
    except Exception:
        pass
    prefix = Path(sys.prefix).as_posix().lower()
    if "/pipx/" in prefix:
        return "pipx"
    if "/uv/tools/" in prefix:
        return "uv"
    return "pip"


def upgrade_command(kind: Optional[str] = None) -> Optional[List[str]]:
    """The command that upgrades this install, or None for a source checkout."""
    kind = kind or install_kind()
    if kind == "pipx":
        return ["pipx", "upgrade", PACKAGE]
    if kind == "uv":
        return ["uv", "tool", "upgrade", PACKAGE]
    if kind == "pip":
        return [sys.executable, "-m", "pip", "install", "--upgrade", PACKAGE]
    return None
