"""
Saved agent conversations.

Each conversation is stored as JSON under ~/.joshu/sessions (or
$JOSHU_HOME/sessions) after every request, so it can be resumed later with
`--resume <id>`, `--continue` or `/resume`.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple

from joshu.core.images import message_text
from joshu.core.paths import joshu_home  # noqa: F401  (re-exported)

if TYPE_CHECKING:
    from joshu.core.agent import Agent

logger = logging.getLogger(__name__)

SESSION_VERSION = 1


class SessionError(Exception):
    """A session can't be found or read."""


@dataclass
class SessionInfo:
    """Summary of a saved session."""

    id: str
    title: str
    cwd: str
    model: str
    created_at: str
    updated_at: str
    message_count: int


def sessions_dir() -> Path:
    return joshu_home() / "sessions"


def _saved_title(session_id: str) -> str:
    try:
        return str(load_session(session_id).get("title") or "")
    except Exception:
        return ""


def save_session(agent: "Agent") -> Path:
    """Write the agent's conversation (without the system prompt) to disk."""
    messages = agent.messages[1:]
    from joshu.core.compaction import SUMMARY_PREFIX

    title = next(
        (
            message_text(m["content"])
            for m in messages
            if m.get("role") == "user"
            and m.get("content")
            and not message_text(m["content"]).startswith(SUMMARY_PREFIX)
        ),
        "",
    )
    if (
        not title
        or messages
        and message_text(messages[0].get("content")).startswith(SUMMARY_PREFIX)
    ):
        # Compaction replaced the first request: prefer the cached in-memory title
        # before falling back to reading the saved session from disk.
        title = getattr(agent, "_initial_title", "") or _saved_title(agent.session_id) or title
    elif title and not getattr(agent, "_initial_title", ""):
        agent._initial_title = " ".join(title.split())[:100]
    data = {
        "version": SESSION_VERSION,
        "id": agent.session_id,
        "title": " ".join((getattr(agent, "title", None) or title).split())[:100],
        "renamed": bool(getattr(agent, "title", None)),
        "cwd": str(agent.cwd),
        "model": getattr(agent.client, "model", ""),
        "created_at": agent.created_at,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "usage": dict(agent.usage),
        "cost": agent.cost.as_dict(),
        "messages": messages,
        "trace": list(getattr(agent, "trace", []) or []),
        "shadow_snapshots": {
            str(k): v for k, v in (getattr(agent, "shadow_snapshots", None) or {}).items()
        },
    }

    directory = sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{agent.session_id}.json"
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)
    return path


def load_session(session_id: str) -> Dict[str, Any]:
    """
    Load a saved session by id (a unique prefix is enough).

    Raises:
        SessionError: when no session, or more than one, matches.
    """
    directory = sessions_dir()
    exact = directory / f"{session_id}.json"
    if exact.is_file():
        return _read(exact)

    matches = sorted(directory.glob(f"{session_id}*.json")) if session_id else []
    if not matches:
        raise SessionError(f"No saved session '{session_id}'. List them with `joshu sessions`.")
    if len(matches) > 1:
        ids = ", ".join(p.stem for p in matches[:5])
        raise SessionError(f"'{session_id}' matches several sessions ({ids}); use more of the id.")
    return _read(matches[0])


def list_sessions(cwd: Optional[Path] = None, limit: int = 20) -> List[SessionInfo]:
    """Saved sessions, most recently updated first; only those for `cwd` if given."""
    directory = sessions_dir()
    if not directory.is_dir():
        return []

    infos = []
    for path in directory.glob("*.json"):
        try:
            data = _read(path)
        except SessionError:
            continue
        if cwd is not None and Path(data.get("cwd", "")) != Path(cwd):
            continue
        infos.append(
            SessionInfo(
                id=data["id"],
                title=data.get("title", ""),
                cwd=data.get("cwd", ""),
                model=data.get("model", ""),
                created_at=data.get("created_at", ""),
                updated_at=data.get("updated_at", ""),
                message_count=len(data.get("messages", [])),
            )
        )
    infos.sort(key=lambda info: info.updated_at, reverse=True)
    return infos[:limit]


def latest_session(cwd: Path) -> Optional[SessionInfo]:
    """The most recently updated session started in `cwd`."""
    sessions = list_sessions(cwd, limit=1)
    return sessions[0] if sessions else None


def delete_session(session_id: str) -> str:
    """
    Delete a saved session (a unique id prefix is enough).

    Returns:
        The full id of the deleted session.

    Raises:
        SessionError: when no session, or more than one, matches.
    """
    session = load_session(session_id)
    (sessions_dir() / f"{session['id']}.json").unlink()
    return session["id"]


def recent_prompts(cwd: Optional[Path] = None, limit: int = 20) -> List[Tuple[str, str]]:
    """
    The user's most recent requests, oldest first, as (session id, text).

    Notes the agent added to a request (e.g. after an undo) and compaction
    summaries are left out.
    """
    from joshu.core.compaction import SUMMARY_PREFIX

    prompts: List[Tuple[str, str]] = []
    for info in list_sessions(cwd, limit=100):
        try:
            messages = load_session(info.id)["messages"]
        except SessionError:
            continue
        for message in reversed(messages):
            text = message_text(message.get("content"))
            if message.get("role") != "user" or not text or text.startswith(SUMMARY_PREFIX):
                continue
            if text.startswith("[Note:") and "\n\n" in text:
                text = text.rsplit("\n\n", 1)[1]
            prompts.append((info.id, text))
            if len(prompts) >= limit:
                return list(reversed(prompts))
    return list(reversed(prompts))


def _read(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SessionError(f"Could not read session {path.name}: {e}") from e
    if not isinstance(data, dict) or "id" not in data or "messages" not in data:
        raise SessionError(f"{path.name} is not a Joshu session")
    return data
