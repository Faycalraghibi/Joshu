"""Phase 7 regression tests: session single-read/mtime optimization, atomic JSON writes,
MCP __version__ SCC break, and mcp/extras -> mcp/discovery consolidation."""

from __future__ import annotations

import ast
import asyncio
import json
import os
import stat
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from joshu.core import fs_atomic, permissions, sessions, updates
from joshu.core.context_provider import ContextProvider
from joshu.core.storage.base import EntryType, StorageEntry
from joshu.core.storage.json_file import JsonFileStorage
from joshu.mcp import discovery, extras, oauth
from joshu.mcp.schemas import (
    MCPPromptDefinition,
    MCPResourceDefinition,
    MCPServerConfig,
)


def _write_session_file(
    session_id: str,
    cwd: Path,
    title: str,
    messages: list[dict[str, str]],
    *,
    updated_at: str,
    mtime: float,
) -> Path:
    directory = sessions.sessions_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{session_id}.json"
    data = {
        "version": 1,
        "id": session_id,
        "title": title,
        "cwd": str(cwd),
        "model": "test-model",
        "created_at": updated_at,
        "updated_at": updated_at,
        "messages": messages,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


class TestSessionsSingleReadAndMtimeCutoff:
    def test_list_sessions_stops_early_after_limit_by_mtime(self, tmp_path, monkeypatch):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        base = 1_700_000_000.0
        for idx in range(15):
            _write_session_file(
                f"sess_{idx:02d}",
                cwd,
                f"Session {idx}",
                [{"role": "user", "content": f"hello {idx}"}],
                updated_at=f"2026-12-01T00:00:{idx:02d}",
                mtime=base + idx * 10,
            )

        reads: list[str] = []
        real_read = sessions._read

        def counting_read(path: Path):
            reads.append(path.stem)
            return real_read(path)

        monkeypatch.setattr(sessions, "_read", counting_read)

        result = sessions.list_sessions(cwd=cwd, limit=3)
        assert [s.id for s in result] == ["sess_14", "sess_13", "sess_12"]
        assert len(reads) == 3

    def test_search_sessions_reads_each_file_once_and_stops_early(self, tmp_path, monkeypatch):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        base = 1_700_000_000.0
        for idx in range(10):
            _write_session_file(
                f"s_{idx:02d}",
                cwd,
                f"Task {idx}",
                [
                    {"role": "user", "content": f"needle keyword in {idx}"},
                    {"role": "assistant", "content": "done"},
                ],
                updated_at=f"2026-12-01T00:00:{idx:02d}",
                mtime=base + idx * 10,
            )

        reads: list[str] = []
        real_read = sessions._read

        def counting_read(path: Path):
            reads.append(path.stem)
            return real_read(path)

        monkeypatch.setattr(sessions, "_read", counting_read)

        matches = sessions.search_sessions("needle keyword", cwd=cwd, limit=2)
        assert [m.info.id for m in matches] == ["s_09", "s_08"]
        # Each matched file read exactly once; older files never opened.
        assert reads == ["s_09", "s_08"]

        reads.clear()
        all_matches = sessions.search_sessions("needle", cwd=cwd, limit=20)
        assert len(all_matches) == 10
        # Every file read once, never twice.
        assert len(reads) == 10
        assert len(set(reads)) == 10

    def test_recent_prompts_reads_each_file_once_and_stops_early(self, tmp_path, monkeypatch):
        cwd = tmp_path / "proj"
        cwd.mkdir()
        base = 1_700_000_000.0
        for idx in range(6):
            _write_session_file(
                f"rp_{idx:02d}",
                cwd,
                f"Session {idx}",
                [
                    {"role": "user", "content": f"prompt {idx}a"},
                    {"role": "assistant", "content": "ok"},
                    {"role": "user", "content": f"prompt {idx}b"},
                ],
                updated_at=f"2026-12-01T00:00:{idx:02d}",
                mtime=base + idx * 10,
            )

        reads: list[str] = []
        real_read = sessions._read

        def counting_read(path: Path):
            reads.append(path.stem)
            return real_read(path)

        monkeypatch.setattr(sessions, "_read", counting_read)

        prompts = sessions.recent_prompts(cwd=cwd, limit=3)
        assert prompts == [
            ("rp_04", "prompt 4b"),
            ("rp_05", "prompt 5a"),
            ("rp_05", "prompt 5b"),
        ]
        # Only the 2 newest files were read, each exactly once.
        assert reads == ["rp_05", "rp_04"]


class TestAtomicWriteJsonAndCallSites:
    def test_atomic_write_json_posix_mode_uses_os_open_excl(self, tmp_path, monkeypatch):
        target = tmp_path / "secret.json"
        open_calls: list[tuple[Path, int, int]] = []
        real_os_open = os.open

        def spy_os_open(path, flags, mode=0o777, *args, **kwargs):
            open_calls.append((Path(path), flags, mode))
            return real_os_open(path, flags, mode, *args, **kwargs)

        monkeypatch.setattr(fs_atomic, "_is_posix", lambda: True)
        monkeypatch.setattr(fs_atomic.os, "open", spy_os_open)

        fs_atomic.atomic_write_json(target, {"token": "abc"}, mode=0o600)

        assert json.loads(target.read_text(encoding="utf-8")) == {"token": "abc"}
        assert len(open_calls) == 1
        tmp_path_used, flags, mode = open_calls[0]
        assert tmp_path_used.parent == tmp_path
        assert tmp_path_used.name.endswith(".tmp")
        assert (flags & os.O_WRONLY) == os.O_WRONLY
        assert (flags & os.O_CREAT) == os.O_CREAT
        assert (flags & os.O_EXCL) == os.O_EXCL
        assert mode == 0o600
        # No leftover temp files
        assert list(tmp_path.glob("*.tmp")) == []

    @pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits are only enforced on POSIX")
    def test_atomic_write_json_sets_real_posix_0600(self, tmp_path):
        target = tmp_path / "oauth.json"
        fs_atomic.atomic_write_json(target, {"access_token": "secret"}, mode=0o600)
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    def test_atomic_write_json_fsync(self, tmp_path, monkeypatch):
        target = tmp_path / "durable.json"
        fsync_calls: list[int] = []
        real_fsync = os.fsync

        def spy_fsync(fd: int):
            fsync_calls.append(fd)
            return real_fsync(fd)

        monkeypatch.setattr(fs_atomic.os, "fsync", spy_fsync)
        fs_atomic.atomic_write_json(target, {"ok": True}, fsync=True)

        assert len(fsync_calls) == 1
        assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}

    def test_save_approval_uses_atomic_write_json(self, tmp_path, monkeypatch):
        approvals = tmp_path / "approvals.json"
        calls: list[tuple[Path, dict]] = []
        real_write = permissions.atomic_write_json

        def spy(path, data, **kwargs):
            calls.append((Path(path), data))
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(permissions, "atomic_write_json", spy)
        permissions._save_approval(approvals, "tools", "edit_file")

        assert len(calls) == 1
        assert calls[0][0] == approvals
        assert json.loads(approvals.read_text(encoding="utf-8")) == {
            "tools": ["edit_file"],
            "commands": [],
        }

    def test_oauth_save_auth_uses_atomic_write_json_0600(self, monkeypatch):
        calls: list[tuple[Path, dict, dict]] = []
        real_write = oauth.atomic_write_json

        def spy(path, data, **kwargs):
            calls.append((Path(path), data, kwargs))
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(oauth, "atomic_write_json", spy)
        saved_path = oauth.save_auth("demo-srv", {"access_token": "tok"})

        assert len(calls) == 1
        assert calls[0][0] == saved_path
        assert calls[0][2].get("mode") == 0o600
        assert oauth.load_auth("demo-srv") == {"access_token": "tok"}

    def test_updates_cache_write_uses_atomic_write_json(self, monkeypatch):
        calls: list[tuple[Path, dict]] = []
        real_write = updates.atomic_write_json

        def spy(path, data, **kwargs):
            calls.append((Path(path), data))
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(updates, "atomic_write_json", spy)
        monkeypatch.setattr(updates, "current_version", lambda: "0.4.0")
        monkeypatch.setattr(
            httpx,
            "get",
            lambda url, **kw: httpx.Response(
                200,
                json={"tag_name": "v9.9.9"},
                request=httpx.Request("GET", url),
            ),
        )

        assert updates.check_for_update(force=True) == "9.9.9"
        assert len(calls) == 1
        assert calls[0][0] == updates.cache_path()
        assert calls[0][1]["latest"] == "9.9.9"

    def test_context_provider_sessions_write_uses_atomic_write_json(self, tmp_path, monkeypatch):
        from joshu.core import context_provider as cp_mod

        calls: list[Path] = []
        real_write = cp_mod.atomic_write_json

        def spy(path, data, **kwargs):
            calls.append(Path(path))
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(cp_mod, "atomic_write_json", spy)
        storage = JsonFileStorage(tmp_path / "data.json")
        provider = ContextProvider(
            storage_backend=storage,
            conversation_log_file=tmp_path / "log.json",
        )
        provider.add_to_history("user", "hello atomic sessions")

        assert (tmp_path / "context_sessions.json") in calls

    def test_json_file_storage_uses_atomic_write_json_with_fsync(self, tmp_path, monkeypatch):
        from joshu.core.storage import json_file as jf_mod

        calls: list[tuple[Path, dict]] = []
        real_write = jf_mod.atomic_write_json

        def spy(path, data, **kwargs):
            calls.append((Path(path), kwargs))
            return real_write(path, data, **kwargs)

        monkeypatch.setattr(jf_mod, "atomic_write_json", spy)
        target = tmp_path / "store.json"
        storage = JsonFileStorage(target)
        ok = storage.save_entry(
            StorageEntry(
                id="e1",
                type=EntryType.MEMORY,
                data={"key": "k", "value": "v"},
                timestamp=1.0,
            )
        )

        assert ok is True
        assert len(calls) == 1
        assert calls[0][0] == target
        assert calls[0][1].get("fsync") is True
        assert not (tmp_path / "store.tmp.json").exists()
        assert json.loads(target.read_text(encoding="utf-8"))["entries"][0]["id"] == "e1"


class TestMcpNoRootJoshuImport:
    def test_mcp_package_does_not_import_joshu_init(self):
        mcp_root = Path(__file__).resolve().parents[2] / "src" / "joshu" / "mcp"
        offenders: list[str] = []

        for py_file in sorted(mcp_root.rglob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module == "joshu":
                    offenders.append(f"{py_file.relative_to(mcp_root)}:{node.lineno}")
                elif isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name == "joshu":
                            offenders.append(f"{py_file.relative_to(mcp_root)}:{node.lineno}")

        assert offenders == [], f"MCP modules importing joshu.__init__: {offenders}"


class TestMcpExtrasDelegationToDiscovery:
    def test_extras_lists_prompts_and_resources_concurrently_and_caches(self, monkeypatch):
        discovery._resource_server_cache.clear()
        discovery._prompt_server_cache.clear()

        registry = MagicMock()
        s1 = MCPServerConfig(name="srv1", enabled=True, command="echo")
        s2 = MCPServerConfig(name="srv2", enabled=True, command="echo")
        s3 = MCPServerConfig(name="offline", enabled=True, command="echo")
        registry.list_servers.return_value = [s1, s2, s3]

        t1 = MagicMock(is_connected=True)
        t2 = MagicMock(is_connected=True)

        res_started: dict[str, asyncio.Event] = {}
        pr_started: dict[str, asyncio.Event] = {}

        async def list_res_1():
            res_started.setdefault("srv1", asyncio.Event()).set()
            await asyncio.wait_for(
                res_started.setdefault("srv2", asyncio.Event()).wait(), timeout=0.5
            )
            return [MCPResourceDefinition(uri="doc://one", name="one", server_name="srv1")]

        async def list_res_2():
            res_started.setdefault("srv2", asyncio.Event()).set()
            await asyncio.wait_for(
                res_started.setdefault("srv1", asyncio.Event()).wait(), timeout=0.5
            )
            return [MCPResourceDefinition(uri="doc://two", name="two", server_name="srv2")]

        async def list_pr_1():
            pr_started.setdefault("srv1", asyncio.Event()).set()
            await asyncio.wait_for(
                pr_started.setdefault("srv2", asyncio.Event()).wait(), timeout=0.5
            )
            return [
                MCPPromptDefinition(
                    name="alpha",
                    description="Alpha",
                    arguments=[{"name": "topic", "required": True}],
                    server_name="srv1",
                )
            ]

        async def list_pr_2():
            pr_started.setdefault("srv2", asyncio.Event()).set()
            await asyncio.wait_for(
                pr_started.setdefault("srv1", asyncio.Event()).wait(), timeout=0.5
            )
            return [MCPPromptDefinition(name="beta", description="Beta", server_name="srv2")]

        t1.list_resources = AsyncMock(side_effect=list_res_1)
        t2.list_resources = AsyncMock(side_effect=list_res_2)
        t1.list_prompts = AsyncMock(side_effect=list_pr_1)
        t2.list_prompts = AsyncMock(side_effect=list_pr_2)
        t1.get_prompt = AsyncMock(return_value="Alpha prompt text")
        t1.read_resource = AsyncMock(return_value="Body one")
        t2.read_resource = AsyncMock(side_effect=RuntimeError("boom"))

        connected = {"srv1": t1, "srv2": t2}
        registry.is_connected.side_effect = lambda name: name in connected
        registry.get_transport.side_effect = lambda name: connected.get(name)
        registry.get_connected_transports.return_value = connected
        registry.connect_server = AsyncMock()

        monkeypatch.setattr(extras, "_registry", lambda: registry)

        # Concurrent resource discovery without connecting `offline`
        resources = extras.list_resources()
        assert [(srv, r.uri) for srv, r in resources] == [
            ("srv1", "doc://one"),
            ("srv2", "doc://two"),
        ]
        registry.connect_server.assert_not_called()
        assert discovery._resource_server_cache["doc://one"] == "srv1"
        assert discovery._resource_server_cache["doc://two"] == "srv2"

        # Concurrent prompt discovery without connecting `offline`
        prompts = extras.list_prompts()
        assert [p.command for p in prompts] == ["srv1:alpha", "srv2:beta"]
        assert discovery._prompt_server_cache["alpha"] == "srv1"
        assert discovery._prompt_server_cache["beta"] == "srv2"

        # Prompt retrieval delegates through discovery.invoke_mcp_prompt
        assert extras.get_prompt_text(prompts[0], {"topic": "perf"}) == "Alpha prompt text"
        t1.get_prompt.assert_awaited_once_with("alpha", {"topic": "perf"})
        with pytest.raises(ValueError, match="needs: topic"):
            extras.get_prompt_text(prompts[0], {})

        # Resource expansion delegates through discovery.read_mcp_resource and handles errors
        expanded, attachments = extras.expand_resource_refs(
            "check @srv1:doc://one, @srv2:doc://two and @unknown:foo"
        )
        assert expanded == (
            "check [resource: srv1:doc://one], [resource: srv2:doc://two] and @unknown:foo"
        )
        assert attachments == [
            "[Resource srv1:doc://one]\nBody one",
            "[Resource srv2:doc://two could not be read: boom]",
        ]
