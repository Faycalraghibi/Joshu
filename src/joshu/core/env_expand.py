"""Shared environment variable expansion helpers (``${VAR}`` and ``${VAR:-default}``)."""

from __future__ import annotations

import os
import re
from typing import Any, Dict, Mapping, Optional

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_variables(text: str, *, keep_unresolved: bool = False) -> str:
    """
    Expand ``${VAR}`` and ``${VAR:-default}`` placeholders using ``os.environ``.

    - ``${VAR}`` expands to ``os.environ[VAR]`` when set, or ``""`` when unset
      (or keeps ``${VAR}`` unchanged when ``keep_unresolved=True``).
    - ``${VAR:-default}`` expands to ``os.environ[VAR]`` when set and non-empty,
      otherwise ``default``.
    """

    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        if default is not None:
            value = os.environ.get(name)
            return value if value else default
        if name in os.environ:
            return os.environ[name]
        return match.group(0) if keep_unresolved else ""

    return _VAR_RE.sub(_replace, text)


def expand_headers(headers: Optional[Mapping[str, Any]]) -> Dict[str, str]:
    """Expand environment variable references in an HTTP headers mapping."""
    return {str(k): expand_variables(str(v)) for k, v in (headers or {}).items()}


def expand_env_mapping(
    env: Optional[Mapping[str, Any]],
    *,
    keep_unresolved: bool = True,
) -> Dict[str, Any]:
    """Expand environment variable references in an env mapping's string values."""
    expanded: Dict[str, Any] = {}
    for key, value in (env or {}).items():
        if isinstance(value, str):
            expanded[key] = expand_variables(value, keep_unresolved=keep_unresolved)
        else:
            expanded[key] = value
    return expanded
