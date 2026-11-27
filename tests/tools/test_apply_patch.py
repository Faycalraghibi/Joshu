"""apply_patch: the Codex patch format, all or nothing."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from test_agent_loop import FakeClient, call, make_agent, text  # noqa: E402

from joshu.tools import filesystem_tools  # noqa: E402
from joshu.tools.apply_patch import (  # noqa: E402
    PatchError,
    apply_patch_tool,
    parse_patch,
    patch_paths,
)


@pytest.fixture
def ws(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


def test_update_add_delete_and_move(ws):
    (ws / "a.py").write_text("def f():\n    return 1\n\nprint(f())\n", encoding="utf-8")
    (ws / "old.txt").write_text("bye\n", encoding="utf-8")
    (ws / "m.txt").write_text("keep\nme\n", encoding="utf-8")
    patch = """*** Begin Patch
*** Update File: a.py
@@ def f():
-    return 1
+    return 2
*** Add File: pkg/new.py
+x = 1
+y = 2
*** Delete File: old.txt
*** Update File: m.txt
*** Move to: moved/m.txt
 keep
-me
+you
*** End Patch"""

    result = apply_patch_tool(patch)

    assert result["success"], result
    assert (ws / "a.py").read_text(encoding="utf-8") == "def f():\n    return 2\n\nprint(f())\n"
    assert (ws / "pkg" / "new.py").read_text(encoding="utf-8") == "x = 1\ny = 2\n"
    assert not (ws / "old.txt").exists()
    assert not (ws / "m.txt").exists()
    assert (ws / "moved" / "m.txt").read_text(encoding="utf-8") == "keep\nyou\n"


def test_a_failing_hunk_changes_nothing(ws):
    (ws / "a.txt").write_text("one\n", encoding="utf-8")
    (ws / "b.txt").write_text("two\n", encoding="utf-8")
    patch = """*** Begin Patch
*** Update File: a.txt
-one
+ONE
*** Update File: b.txt
-not there
+x
*** End Patch"""

    result = apply_patch_tool(patch)

    assert not result["success"]
    assert "b.txt" in result["error"]
    assert (ws / "a.txt").read_text(encoding="utf-8") == "one\n"


def test_crlf_files_keep_their_line_endings(ws):
    (ws / "w.txt").write_bytes(b"a\r\nb\r\n")
    patch = "*** Begin Patch\n*** Update File: w.txt\n a\n-b\n+c\n*** End Patch"

    assert apply_patch_tool(patch)["success"]
    assert (ws / "w.txt").read_bytes() == b"a\r\nc\r\n"


def test_trailing_whitespace_differences_still_match(ws):
    (ws / "t.txt").write_text("x = 1   \ny\n", encoding="utf-8")
    patch = "*** Begin Patch\n*** Update File: t.txt\n-x = 1\n+x = 2\n*** End Patch"

    assert apply_patch_tool(patch)["success"]
    assert (ws / "t.txt").read_text(encoding="utf-8").startswith("x = 2\n")


def test_paths_outside_the_workspace_are_refused(ws):
    patch = "*** Begin Patch\n*** Add File: ../evil.txt\n+x\n*** End Patch"

    assert not apply_patch_tool(patch)["success"]
    assert not (ws.parent / "evil.txt").exists()


def test_adding_an_existing_file_is_refused(ws):
    (ws / "a.txt").write_text("x\n", encoding="utf-8")
    patch = "*** Begin Patch\n*** Add File: a.txt\n+y\n*** End Patch"

    assert not apply_patch_tool(patch)["success"]


def test_malformed_patches_are_explained():
    with pytest.raises(PatchError):
        parse_patch("no markers here")


def test_patch_paths_lists_every_file_touched():
    patch = (
        "*** Begin Patch\n*** Update File: a.txt\n*** Move to: b.txt\n-x\n+y\n"
        "*** Delete File: c.txt\n*** End Patch"
    )
    assert patch_paths(patch) == ["a.txt", "b.txt", "c.txt"]


def test_permissions_ask_and_check_every_path():
    from joshu.core.permissions import (
        PermissionManager,
        PermissionMode,
        PermissionRules,
    )

    asked = []
    manager = PermissionManager(
        PermissionMode.ACCEPT_EDITS,
        approver=lambda r: asked.append(r) or "yes",
        rules=PermissionRules.from_config({}),
    )
    env_patch = "*** Begin Patch\n*** Add File: .env\n+K=1\n*** End Patch"
    git_patch = "*** Begin Patch\n*** Add File: .git/hooks/pre-commit\n+x\n*** End Patch"
    plain = "*** Begin Patch\n*** Add File: ok.txt\n+x\n*** End Patch"

    manager.check("apply_patch", {"patch": plain}, True)
    assert asked == []  # an edit: accept_edits runs it
    manager.check("apply_patch", {"patch": env_patch}, True)
    manager.check("apply_patch", {"patch": git_patch}, True)
    assert len(asked) == 2


def test_offered_directly_to_gpt_models_and_deferred_for_others():
    from joshu.core.deferred_tools import patch_preferred

    assert patch_preferred("gpt-5", "auto")
    assert patch_preferred("openai/gpt-4.1", "auto")
    assert patch_preferred("gpt-5-codex", "auto")
    assert not patch_preferred("claude-opus-5-5", "auto")
    assert patch_preferred("claude-opus-5-5", "patch")
    assert not patch_preferred("gpt-5", "replace")


def test_undo_restores_every_file_of_a_patch_and_removes_added_ones(ws):
    from joshu.core.permissions import PermissionMode

    (ws / "a.txt").write_text("one\n", encoding="utf-8")
    (ws / "b.txt").write_text("two\n", encoding="utf-8")
    patch = (
        "*** Begin Patch\n*** Update File: a.txt\n-one\n+ONE\n*** Delete File: b.txt\n"
        "*** Add File: c.txt\n+three\n*** End Patch"
    )
    agent = make_agent(
        FakeClient([call("apply_patch", patch=patch), text("done")]),
        mode=PermissionMode.ACCEPT_EDITS,
        cwd=ws,
    )

    agent.run("patch")
    assert (ws / "c.txt").exists() and not (ws / "b.txt").exists()
    agent.undo()

    assert (ws / "a.txt").read_text(encoding="utf-8") == "one\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "two\n"
    assert not (ws / "c.txt").exists()


def test_a_write_file_deny_rule_blocks_a_patch_touching_that_path():
    from joshu.core.permissions import (
        PermissionManager,
        PermissionMode,
        PermissionRules,
    )

    manager = PermissionManager(
        PermissionMode.BYPASS,
        rules=PermissionRules.from_config({"deny": ["write_file(secret/*)"]}),
    )
    patch = (
        "*** Begin Patch\n*** Add File: ok.txt\n+x\n*** Add File: secret/k.txt\n+y\n*** End Patch"
    )

    decision = manager.check("apply_patch", {"patch": patch}, True)

    assert not decision.allowed


def test_an_allow_rule_must_cover_every_file():
    from joshu.core.permissions import PermissionRules

    rules = PermissionRules.from_config({"allow": ["apply_patch(src/*)"]})
    inside = "*** Begin Patch\n*** Add File: src/a.py\n+x\n*** End Patch"
    mixed = "*** Begin Patch\n*** Add File: src/a.py\n+x\n*** Add File: other.py\n+y\n*** End Patch"

    assert rules.allows("apply_patch", {"patch": inside}) is not None
    assert rules.allows("apply_patch", {"patch": mixed}) is None


def test_the_approval_preview_is_a_diff(ws):
    from joshu.core.permissions import build_preview

    (ws / "a.txt").write_text("one\n", encoding="utf-8")
    patch = "*** Begin Patch\n*** Update File: a.txt\n-one\n+two\n*** End Patch"

    preview = build_preview("apply_patch", {"patch": patch})

    assert "-one" in preview and "+two" in preview
    assert (ws / "a.txt").read_text(encoding="utf-8") == "one\n"
