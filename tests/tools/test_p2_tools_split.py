"""Tests for Phase 2 split of filesystem_tools and shell_tool into focused modules."""

from __future__ import annotations

from pathlib import Path

import pytest

from joshu.core.sandbox import DockerSandbox
from joshu.core.tool_registry import ToolRegistry, load_builtin_tools
from joshu.tools import (
    apply_patch,
    filesystem_tools,
    shell_policy,
    shell_process,
    shell_tool,
    text_edit,
    workspace,
)


@pytest.fixture(autouse=True)
def restore_globals():
    orig_root = workspace._workspace_root
    orig_extra = list(workspace._extra_dirs)
    orig_config = shell_policy.get_shell_config()
    orig_detachable = shell_process.is_detachable()
    yield
    workspace._workspace_root = orig_root
    workspace._extra_dirs[:] = orig_extra
    shell_policy.set_shell_config(orig_config)
    shell_process.set_detachable(orig_detachable)


class TestWorkspaceModule:
    def test_public_workspace_api_and_context_override(self, tmp_path):
        main_dir = tmp_path / "main"
        worktree_dir = tmp_path / "worktree"
        extra_dir = tmp_path / "extra"
        main_dir.mkdir()
        worktree_dir.mkdir()
        extra_dir.mkdir()

        workspace.set_workspace_root(main_dir)
        assert workspace.get_workspace_root() == main_dir.resolve()
        assert workspace.context_root() is None

        added = workspace.add_workspace_dir(extra_dir)
        assert added == extra_dir.resolve()
        assert extra_dir.resolve() in workspace.workspace_dirs()

        nested = extra_dir / "nested" / "file.py"
        assert workspace.resolve_path(str(nested)) == nested.resolve()
        assert workspace.matching_root(nested.resolve()) == extra_dir.resolve()
        assert Path(
            workspace.relative_to_root(nested.resolve(), extra_dir.resolve())
        ).as_posix() == ("nested/file.py")

        with workspace.workspace(worktree_dir):
            assert workspace.context_root() == worktree_dir.resolve()
            assert workspace.get_workspace_root() == worktree_dir.resolve()
            assert workspace.resolve_path("sub.py") == (worktree_dir / "sub.py").resolve()

        assert workspace.context_root() is None
        assert workspace.get_workspace_root() == main_dir.resolve()

    def test_filesystem_tools_reexports_and_mutable_state_sync(self, tmp_path):
        assert filesystem_tools._extra_dirs is workspace._extra_dirs
        assert filesystem_tools.resolve_path is workspace.resolve_path
        assert filesystem_tools.set_workspace_root is workspace.set_workspace_root
        assert filesystem_tools.get_workspace_root is workspace.get_workspace_root
        assert filesystem_tools.workspace is workspace.workspace
        assert filesystem_tools.context_root is workspace.context_root

        # Direct mutation via filesystem_tools._workspace_root propagates to workspace
        filesystem_tools.set_workspace_root(tmp_path)
        assert filesystem_tools._workspace_root == tmp_path.resolve()
        assert workspace._workspace_root == tmp_path.resolve()

        filesystem_tools._workspace_root = None
        assert workspace._workspace_root is None
        assert filesystem_tools._workspace_root is None

        # Direct mutation via workspace._workspace_root propagates to filesystem_tools
        workspace._workspace_root = tmp_path.resolve()
        assert filesystem_tools._workspace_root == tmp_path.resolve()


class TestTextEditModule:
    def test_public_text_edit_helpers(self):
        assert text_edit.detect_line_ending("a\r\nb\r\n") == "\r\n"
        assert text_edit.detect_line_ending(b"a\r\nb\r\n") == "\r\n"
        assert text_edit.detect_line_ending("a\nb\n") == "\n"
        assert text_edit.with_line_endings("a\nb\r\nc", "\r\n") == "a\r\nb\r\nc"

        diff = text_edit.generate_diff("a\nb\n", "a\nc\n", "sample.txt")
        assert "--- a/sample.txt" in diff
        assert "+++ b/sample.txt" in diff
        assert "-b" in diff and "+c" in diff

        replaced = text_edit.tolerant_replace(
            "    x = 1\n    y = 2\n", "x = 1\ny = 2", "x = 10\ny = 2"
        )
        assert replaced is not None
        assert replaced[0] == "    x = 10\n    y = 2\n"

        hint = text_edit.closest_match("def alpha():\n    return 1\n", "def alpha():\n    return 2")
        assert "closest_match" in hint and "hint" in hint

    def test_filesystem_tools_text_edit_backward_compat_reexports(self):
        assert filesystem_tools._with_line_endings is text_edit.with_line_endings
        assert filesystem_tools.with_line_endings is text_edit.with_line_endings
        assert filesystem_tools._closest_match is text_edit.closest_match
        assert filesystem_tools.closest_match is text_edit.closest_match
        assert filesystem_tools.tolerant_replace is text_edit.tolerant_replace
        assert filesystem_tools.generate_diff is text_edit.generate_diff
        assert filesystem_tools.detect_line_ending is text_edit.detect_line_ending

    def test_apply_patch_plan_still_available(self, tmp_path):
        workspace.set_workspace_root(tmp_path)
        target = tmp_path / "demo.txt"
        target.write_bytes(b"hello\n")
        changes = apply_patch.parse_patch(
            "*** Begin Patch\n*** Update File: demo.txt\n@@\n-hello\n+world\n*** End Patch"
        )
        plan = apply_patch._plan(changes)
        assert len(plan) == 1
        assert plan[0][0] == "demo.txt"
        assert plan[0][3] == "world\n"


class TestShellSplitModules:
    def test_shell_policy_exports_and_sandbox_deduplication(self, tmp_path):
        assert shell_policy.ShellToolConfig is shell_policy.ShellConfig
        assert shell_tool.ShellToolConfig is shell_policy.ShellToolConfig
        assert shell_tool.ShellConfig is shell_policy.ShellToolConfig

        custom = shell_policy.ShellToolConfig(timeout=42, allowlist=["echo"])
        shell_policy.set_shell_config(custom)
        assert shell_tool.get_shell_config() is custom
        assert shell_policy.is_command_allowed("echo ok")[0] is True
        assert shell_policy.is_command_allowed("ls")[0] is False

        main_ws = tmp_path / "main"
        wt_ws = tmp_path / "wt"
        main_ws.mkdir()
        wt_ws.mkdir()
        box = DockerSandbox(main_ws, image="alpine:3")
        shell_tool.set_shell_sandbox(box)
        assert shell_policy.get_shell_config().sandbox is box

        # Both _sandboxed and _sandboxed_argv respect worktree context_root via _current_sandbox
        with workspace.workspace(wt_ws):
            wrapped_line = shell_policy._sandboxed("echo hi", None)
            wrapped_argv = shell_policy._sandboxed_argv("echo a\necho b", None)
            assert str(wt_ws.resolve()) in wrapped_line
            assert any(str(wt_ws.resolve()) in arg for arg in wrapped_argv)

        shell_tool.set_shell_refusal("sandbox required")
        assert shell_policy.get_shell_config().refusal == "sandbox required"

    def test_shell_process_exports_and_shared_formatting(self):
        assert shell_tool._background_processes is shell_process._background_processes
        assert shell_tool._background_processes_lock is shell_process._background_processes_lock
        assert shell_tool.ProcessInfo is shell_process.ProcessInfo
        assert shell_tool.run_shell_command is shell_process.run_shell_command
        assert shell_tool.run_detachable is shell_process.run_detachable

        cleaned = shell_process.strip_ansi_codes("\x1b[32mgreen\x1b[0m")
        assert cleaned == "green"

        out, err = shell_process.format_command_output(
            "\x1b[31m" + "a" * 30 + "\x1b[0m",
            "b" * 30,
            strip_colors=True,
            max_output=10,
        )
        assert out == "a" * 10 + "\n... (truncated)"
        assert err == "b" * 10 + "\n... (truncated)"

    def test_shell_tool_monkeypatch_propagation(self, monkeypatch):
        monkeypatch.setattr(shell_tool.os, "name", "nt")
        monkeypatch.setattr(shell_tool, "git_bash", lambda: None)
        assert shell_policy.git_bash() is None
        assert shell_tool.multiline_error("a\nb") == shell_policy.MULTILINE_ON_WINDOWS

        sentinel_group = {"start_new_session": True}
        monkeypatch.setattr(shell_tool, "NEW_GROUP", sentinel_group)
        assert shell_process.NEW_GROUP is sentinel_group

        shell_tool.set_detachable(True)
        assert shell_process.is_detachable() is True
        shell_tool.set_detachable(False)
        assert shell_process.is_detachable() is False


class TestToolRegistryReloadInvariant:
    def test_load_builtin_tools_re_registers_all_fs_and_shell_tools_after_clear(self, tmp_path):
        workspace.set_workspace_root(tmp_path)
        registry = ToolRegistry()
        registry.clear()
        assert registry.list_tools() == []

        load_builtin_tools()
        names = set(registry.list_tools())
        expected_fs = {
            "list_directory",
            "read_file",
            "write_file",
            "delete_file",
            "glob",
            "search_file_content",
            "replace",
        }
        expected_shell = {
            "run_shell_command",
            "bash_output",
            "bash_input",
            "kill_bash",
        }
        assert expected_fs.issubset(names)
        assert expected_shell.issubset(names)
        # Reloading filesystem_tools does not clobber canonical workspace state
        assert workspace._workspace_root == tmp_path.resolve()
        assert filesystem_tools._workspace_root == tmp_path.resolve()
