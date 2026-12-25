"""
IDE Integration Schemas.

Defines data structures for IDE context and communication.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional


@dataclass
class CursorPosition:
    """Cursor position in a file."""

    line: int
    column: int

    def to_dict(self) -> Dict[str, int]:
        """Convert to dictionary for JSON serialization."""
        return {"line": self.line, "column": self.column}

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CursorPosition":
        """Create from dictionary."""
        return cls(
            line=int(data.get("line", 0)),
            column=int(data.get("column", 0)),
        )


@dataclass
class FileInfo:
    """Information about an open file."""

    path: str
    language: str = ""
    is_active: bool = False

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "path": self.path,
            "language": self.language,
            "is_active": self.is_active,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "FileInfo":
        """Create from dictionary, FileInfo, or path string."""
        if isinstance(data, cls):
            return data
        if isinstance(data, str):
            return cls(path=data)
        if isinstance(data, dict):
            return cls(
                path=str(data.get("path", "")),
                language=str(data.get("language", "")),
                is_active=bool(data.get("is_active", False)),
            )
        return cls(path=str(data))


@dataclass(init=False)
class IdeContext:
    """
    Context from the IDE.

    Single source of truth for the user's current editor state across
    the IDE HTTP server, CLI client, and VS Code companion extension.
    """

    # Workspace information
    workspace_path: str = ""

    # Open files (most recent first)
    recent_files: List[FileInfo] = field(default_factory=list)

    # Active file information
    active_file: Optional[str] = None
    cursor_position: Optional[CursorPosition] = None

    # Selected text (limited to prevent excessive data)
    selected_text: str = ""

    # IDE metadata
    ide_type: str = "vscode"
    ide_version: str = ""
    updated_at: str = field(
        default_factory=lambda: datetime.now().isoformat(),
        compare=False,
    )

    def __init__(
        self,
        workspace_path: str = "",
        recent_files: Optional[List[Any]] = None,
        active_file: Optional[str] = None,
        cursor_position: Optional[CursorPosition] = None,
        selected_text: str = "",
        ide_type: str = "vscode",
        ide_version: str = "",
        updated_at: Optional[str] = None,
        *,
        cursor_line: Optional[int] = None,
        cursor_column: Optional[int] = None,
    ) -> None:
        self.workspace_path = workspace_path
        self.recent_files = [FileInfo.from_dict(f) for f in (recent_files or [])]
        self.active_file = active_file
        if cursor_position is not None:
            self.cursor_position = cursor_position
        elif cursor_line is not None or cursor_column is not None:
            self.cursor_position = CursorPosition(
                line=cursor_line or 0,
                column=cursor_column or 0,
            )
        else:
            self.cursor_position = None
        self.selected_text = selected_text
        self.ide_type = ide_type
        self.ide_version = ide_version
        self.updated_at = updated_at if updated_at is not None else datetime.now().isoformat()

    @property
    def cursor_line(self) -> int:
        """Current 1-based cursor line (0 when no cursor position is set)."""
        return self.cursor_position.line if self.cursor_position else 0

    @property
    def cursor_column(self) -> int:
        """Current 1-based cursor column (0 when no cursor position is set)."""
        return self.cursor_position.column if self.cursor_position else 0

    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for JSON serialization."""
        return {
            "workspace_path": self.workspace_path,
            "recent_files": [f.to_dict() for f in self.recent_files],
            "active_file": self.active_file,
            "cursor_position": (self.cursor_position.to_dict() if self.cursor_position else None),
            "selected_text": self.selected_text,
            "ide_type": self.ide_type,
            "ide_version": self.ide_version,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "IdeContext":
        """Create from dictionary (accepting snake_case or camelCase keys)."""
        cursor = data.get("cursor_position")
        if cursor is None and "cursorPosition" in data:
            cursor = data.get("cursorPosition")
        cursor_pos: Optional[CursorPosition] = None
        if isinstance(cursor, CursorPosition):
            cursor_pos = cursor
        elif isinstance(cursor, dict):
            cursor_pos = CursorPosition.from_dict(cursor)

        recent = data.get("recent_files")
        if recent is None:
            recent = data.get("recentFiles", [])

        workspace = data.get("workspace_path")
        if workspace is None:
            workspace = data.get("workspacePath", "")

        active = data.get("active_file")
        if active is None and "activeFile" in data:
            active = data.get("activeFile")

        selected = data.get("selected_text")
        if selected is None:
            selected = data.get("selectedText", "")

        return cls(
            workspace_path=workspace or "",
            recent_files=[FileInfo.from_dict(f) for f in (recent or [])],
            active_file=active,
            cursor_position=cursor_pos,
            selected_text=selected or "",
            ide_type=data.get("ide_type", "vscode"),
            ide_version=data.get("ide_version", ""),
            updated_at=data.get("updated_at"),
        )


@dataclass
class DiffProposal:
    """
    A proposed file modification.

    Single source of truth for diff proposals sent from CLI to IDE
    for native diff display.
    """

    file_path: str
    original_content: str
    proposed_content: str
    description: str = ""
    proposal_id: str = ""
    status: str = "pending"  # pending, accepted, rejected, cancelled
    created_at: str = field(
        default_factory=lambda: datetime.now().isoformat(),
        compare=False,
    )

    def summary(self) -> Dict[str, Any]:
        """Convert to summary dictionary for pending-proposal listing."""
        return {
            "proposal_id": self.proposal_id,
            "file_path": self.file_path,
            "description": self.description,
            "status": self.status,
        }

    def to_dict(self) -> Dict[str, Any]:
        """Convert to full dictionary for JSON serialization."""
        return {
            **self.summary(),
            "original_content": self.original_content,
            "proposed_content": self.proposed_content,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DiffProposal":
        """Create from dictionary."""
        return cls(
            proposal_id=data.get("proposal_id", ""),
            file_path=data.get("file_path", ""),
            original_content=data.get("original_content", ""),
            proposed_content=data.get("proposed_content", ""),
            description=data.get("description", ""),
            status=data.get("status", "pending"),
            created_at=data.get("created_at") or datetime.now().isoformat(),
        )
