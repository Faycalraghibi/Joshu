"""
Snapshots of the project in a hidden git repository.

Before each request the agent records the project's files (what git would
track: .gitignore rules apply) as a commit in a repository under
~/.joshu/checkpoints/<project>/, never in the project or its own .git. /rewind
restores a snapshot, which also undoes changes made by shell commands, and
the snapshot ids are saved with the session, so it works after a resume.

Only inside a git repository (a home directory or a disk root is never
snapshotted). Every git command has a time limit; when one fails, snapshots
are turned off for the session and the in-memory checkpoints still work.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

GIT_TIMEOUT = 30
_IDENTITY = {
    "GIT_AUTHOR_NAME": "joshu",
    "GIT_AUTHOR_EMAIL": "joshu@localhost",
    "GIT_COMMITTER_NAME": "joshu",
    "GIT_COMMITTER_EMAIL": "joshu@localhost",
}


class ShadowError(RuntimeError):
    """A git command for the snapshot repository failed."""


class ShadowRepo:
    """The hidden snapshot repository of one project."""

    def __init__(self, work_tree: Path, git_dir: Path) -> None:
        self.work_tree = work_tree
        self.git_dir = git_dir

    @classmethod
    def for_project(cls, cwd: Path) -> Optional["ShadowRepo"]:
        """The project's snapshot repository, or None outside a git repository."""
        from joshu.core.auto_memory import project_key
        from joshu.core.instructions import find_repo_root
        from joshu.core.paths import joshu_home

        root = find_repo_root(Path(cwd))
        if root is None or root == Path.home().resolve() or root.parent == root:
            return None
        git_dir = joshu_home() / "checkpoints" / project_key(root)
        return cls(root, git_dir)

    # ------------------------------------------------------------------ git

    def _git(self, *args: str, input_text: Optional[str] = None) -> str:
        env = {**os.environ, **_IDENTITY, "GIT_INDEX_FILE": str(self.git_dir / "index")}
        env.pop("GIT_DIR", None)
        env.pop("GIT_WORK_TREE", None)
        try:
            done = subprocess.run(
                [
                    "git",
                    f"--git-dir={self.git_dir}",
                    f"--work-tree={self.work_tree}",
                    "-c",
                    "core.autocrlf=false",
                    "-c",
                    "core.safecrlf=false",
                    *args,
                ],
                cwd=self.work_tree,
                env=env,
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=GIT_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ShadowError(f"git {args[0]}: {e}") from e
        if done.returncode != 0:
            raise ShadowError(f"git {args[0]}: {done.stderr.strip()[:300]}")
        return done.stdout

    def _ensure(self) -> None:
        if (self.git_dir / "HEAD").is_file():
            return
        self.git_dir.mkdir(parents=True, exist_ok=True)
        self._git("init", "-q")
        # The project's own .gitignore files apply (they are in the work tree);
        # never record the project's .git
        exclude = self.git_dir / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        exclude.write_text(".git\n", encoding="utf-8")

    def _tree(self) -> str:
        """The work tree's current state as a tree object."""
        self._ensure()
        self._git("add", "-A", "--ignore-errors", ".")
        return self._git("write-tree").strip()

    # --------------------------------------------------------------- public

    def snapshot(self, label: str) -> str:
        """Record the project's files; returns the snapshot id (a commit)."""
        tree = self._tree()
        message = " ".join(label.split())[:200] or "snapshot"
        return self._git("commit-tree", tree, "-m", message).strip()

    def restore(self, snapshot: str) -> List[Path]:
        """
        Put the project's files back as they were at `snapshot`. The current
        state is recorded first (restore_point). Returns the paths that changed.
        """
        now = self._tree()
        self.restore_point = self._git("commit-tree", now, "-m", "before rewind").strip()
        target_tree = self._git("rev-parse", f"{snapshot}^{{tree}}").strip()
        changes = self._git("diff-tree", "-r", "--name-status", "--no-renames", target_tree, now)
        changed: List[Path] = []
        for line in changes.splitlines():
            status, _, name = line.partition("\t")
            if not name:
                continue
            path = self.work_tree / name
            changed.append(path)
            if status.startswith("A"):  # added since the snapshot
                try:
                    path.unlink()
                except OSError as e:
                    logger.warning(f"Could not remove {path}: {e}")
        self._git("read-tree", target_tree)
        self._git("checkout-index", "-a", "-f")
        return changed

    restore_point: Optional[str] = None
