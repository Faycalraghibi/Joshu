"""`ask` permission rules, and "don't ask again" answers saved for the project."""

import pytest

from joshu.core.permissions import (
    ApprovalChoice,
    PermissionManager,
    PermissionMode,
    PermissionRules,
)


class Approver:
    def __init__(self, answer=ApprovalChoice.YES):
        self.answer = answer
        self.asked = []

    def __call__(self, request):
        self.asked.append(request)
        return self.answer


def rules(**kinds):
    return PermissionRules.from_config(kinds)


def test_ask_rule_asks_even_when_an_allow_rule_matches():
    approver = Approver()
    manager = PermissionManager(
        approver=approver,
        rules=rules(allow=["run_shell_command(git *)"], ask=["run_shell_command(git push*)"]),
    )

    assert manager.check("run_shell_command", {"command": "git push origin main"}, True).allowed
    assert len(approver.asked) == 1
    assert "git push" in (approver.asked[0].warning or "")

    manager.check("run_shell_command", {"command": "git status"}, True)
    assert len(approver.asked) == 1


def test_ask_rule_asks_in_accept_edits_and_for_read_only_tools():
    approver = Approver()
    manager = PermissionManager(
        PermissionMode.ACCEPT_EDITS,
        approver=approver,
        rules=rules(ask=["write_file(*.lock)", "read_file(secrets/*)"]),
    )

    manager.check("write_file", {"path": "poetry.lock"}, True)
    manager.check("read_file", {"path": "secrets/a.txt"}, False)
    manager.check("write_file", {"path": "app.py"}, True)

    assert [r.tool_name for r in approver.asked] == ["write_file", "read_file"]


def test_ask_rule_matches_any_part_of_a_chained_command():
    approver = Approver()
    manager = PermissionManager(
        approver=approver,
        rules=rules(allow=["run_shell_command(npm *)"], ask=["run_shell_command(npm publish*)"]),
    )

    manager.check("run_shell_command", {"command": "npm test && npm publish"}, True)

    assert len(approver.asked) == 1


def test_ask_rule_without_anyone_to_approve_denies():
    manager = PermissionManager(approver=None, rules=rules(ask=["web_fetch"]))

    decision = manager.check("web_fetch", {"url": "https://example.com"}, False)

    assert not decision.allowed


def test_ask_rule_is_not_offered_always_allow():
    approver = Approver(ApprovalChoice.ALWAYS)
    manager = PermissionManager(approver=approver, rules=rules(ask=["run_shell_command(make*)"]))

    manager.check("run_shell_command", {"command": "make deploy"}, True)
    manager.check("run_shell_command", {"command": "make deploy"}, True)

    assert len(approver.asked) == 2


def test_bypass_skips_ask_rules():
    approver = Approver()
    manager = PermissionManager(
        PermissionMode.BYPASS, approver=approver, rules=rules(ask=["write_file"])
    )

    assert manager.check("write_file", {"path": "a.py"}, True).allowed
    assert approver.asked == []


def test_deny_still_beats_ask():
    approver = Approver()
    manager = PermissionManager(
        approver=approver, rules=rules(ask=["write_file"], deny=["write_file(*.env)"])
    )

    assert not manager.check("write_file", {"path": "prod.env"}, True).allowed
    assert approver.asked == []


# ------------------------------------------------------------ saved approvals


@pytest.fixture
def approvals_file(tmp_path):
    return tmp_path / "approvals.json"


def test_always_for_project_is_saved_and_read_by_the_next_session(approvals_file):
    first = PermissionManager(
        approver=Approver(ApprovalChoice.ALWAYS_PROJECT),
        rules=rules(),
        approvals_file=approvals_file,
    )
    first.check("run_shell_command", {"command": "npm test -- --watch=false"}, True)
    first.check("web_fetch", {"url": "https://example.com"}, True)

    approver = Approver(ApprovalChoice.NO)
    second = PermissionManager(approver=approver, rules=rules(), approvals_file=approvals_file)

    assert second.check("run_shell_command", {"command": "npm test"}, True).allowed
    assert second.check("web_fetch", {"url": "https://other.org"}, True).allowed
    assert approver.asked == []
    assert not second.check("run_shell_command", {"command": "npm publish"}, True).allowed


def test_always_for_the_session_is_not_saved(approvals_file):
    manager = PermissionManager(
        approver=Approver(ApprovalChoice.ALWAYS), rules=rules(), approvals_file=approvals_file
    )
    manager.check("run_shell_command", {"command": "npm test"}, True)

    assert not approvals_file.exists()


def test_a_broken_approvals_file_is_ignored(approvals_file):
    approvals_file.write_text("{not json", encoding="utf-8")
    approver = Approver()
    manager = PermissionManager(approver=approver, rules=rules(), approvals_file=approvals_file)

    manager.check("run_shell_command", {"command": "npm test"}, True)

    assert len(approver.asked) == 1


def test_saved_approvals_do_not_beat_ask_rules(approvals_file):
    PermissionManager(
        approver=Approver(ApprovalChoice.ALWAYS_PROJECT),
        rules=rules(),
        approvals_file=approvals_file,
    ).check("run_shell_command", {"command": "git push"}, True)

    approver = Approver()
    manager = PermissionManager(
        approver=approver,
        rules=rules(ask=["run_shell_command(git push*)"]),
        approvals_file=approvals_file,
    )
    manager.check("run_shell_command", {"command": "git push"}, True)

    assert len(approver.asked) == 1


def test_project_approvals_path_is_outside_the_project(tmp_path, monkeypatch):
    from joshu.core.permissions import project_approvals_file

    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    path = project_approvals_file(tmp_path / "repo")

    assert str(path).startswith(str(tmp_path / "home"))
    assert path.name == "approvals.json"


def test_managed_ask_rules_are_added_to_everyone_elses():
    from joshu.core.config import _union_rules

    merged = _union_rules({"allow": ["a"]}, {"ask": ["run_shell_command(git push*)"]})

    assert merged["ask"] == ["run_shell_command(git push*)"]
    assert merged["allow"] == ["a"]
