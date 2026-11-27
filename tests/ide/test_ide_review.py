"""Edits reviewed as diffs in the editor; the editor's selection in the agent's context."""

import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))
from test_agent_loop import FakeClient, call, make_agent, text  # noqa: E402

from joshu.core.permissions import ApprovalChoice, ApprovalRequest  # noqa: E402
from joshu.ide.review import (  # noqa: E402
    ide_context_note,
    ide_review_approver,
    proposed_changes,
)
from joshu.ide.server import IDEServer, ServerConfig  # noqa: E402
from joshu.tools import filesystem_tools  # noqa: E402


@pytest.fixture
def ws(tmp_path):
    filesystem_tools.set_workspace_root(tmp_path)
    yield tmp_path
    filesystem_tools._workspace_root = None


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    ide = IDEServer(ServerConfig())
    ide.start_sync()
    yield ide
    ide.stop_sync()


class Extension:
    """Does what the VS Code companion does: polls, reads the diff, answers."""

    def __init__(self, server, answer="accept"):
        self.base = f"http://127.0.0.1:{server.port}"
        self.headers = {"Authorization": f"Bearer {server.config.token}"}
        self.answer = answer
        self.seen = []
        self._stop = threading.Event()
        httpx.post(f"{self.base}/context", json={"active_file": None}, headers=self.headers)

    def run(self):
        while not self._stop.is_set():
            pending = httpx.get(f"{self.base}/diff/pending", headers=self.headers).json()
            for item in pending["proposals"]:
                full = httpx.get(f"{self.base}/diff/{item['proposal_id']}", headers=self.headers)
                self.seen.append(full.json())
                httpx.post(
                    f"{self.base}/diff/{item['proposal_id']}/{self.answer}", headers=self.headers
                )
            time.sleep(0.02)

    def __enter__(self):
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self.thread.join(2)


def request_for(path):
    return ApprovalRequest(
        "replace", {"path": str(path), "old_string": "one", "new_string": "two"}, "diff"
    )


def test_an_accepted_diff_approves_the_edit(ws, server):
    (ws / "a.txt").write_bytes(b"one\n")
    approve = ide_review_approver(lambda r: pytest.fail("terminal asked"), server)

    with Extension(server) as extension:
        answer = approve(request_for(ws / "a.txt"))

    assert answer == ApprovalChoice.YES
    assert extension.seen[0]["original_content"] == "one\n"
    assert extension.seen[0]["proposed_content"] == "two\n"


def test_a_rejected_diff_declines_with_feedback(ws, server):
    (ws / "a.txt").write_bytes(b"one\n")
    approve = ide_review_approver(lambda r: pytest.fail("terminal asked"), server)
    request = request_for(ws / "a.txt")

    with Extension(server, answer="reject"):
        answer = approve(request)

    assert answer == ApprovalChoice.NO
    assert "rejected" in request.feedback


def test_without_an_extension_the_terminal_asks(ws, server):
    (ws / "a.txt").write_bytes(b"one\n")
    approve = ide_review_approver(lambda r: "terminal", server)

    assert approve(request_for(ws / "a.txt")) == "terminal"


def test_no_answer_in_time_falls_back_to_the_terminal_and_withdraws(ws, server):
    (ws / "a.txt").write_bytes(b"one\n")
    server.extension_seen = time.monotonic()
    approve = ide_review_approver(lambda r: "terminal", server, timeout=0.1)

    assert approve(request_for(ws / "a.txt")) == "terminal"
    assert all(p.status == "cancelled" for p in server.proposals.values())


def test_shell_commands_and_flagged_calls_stay_in_the_terminal(ws, server):
    server.extension_seen = time.monotonic()
    approve = ide_review_approver(lambda r: "terminal", server)

    assert approve(ApprovalRequest("run_shell_command", {"command": "ls"}, "$ ls")) == "terminal"
    flagged = request_for(ws / "a.txt")
    flagged.warning = "inside .git"
    assert approve(flagged) == "terminal"


def test_a_patch_is_one_diff_per_file(ws):
    (ws / "a.txt").write_bytes(b"one\n")
    patch = (
        "*** Begin Patch\n*** Update File: a.txt\n-one\n+ONE\n*** Add File: b.txt\n+new\n"
        "*** End Patch"
    )

    changes = proposed_changes("apply_patch", {"patch": patch})

    assert [(Path(p).name, old, new) for p, old, new in changes] == [
        ("a.txt", "one\n", "ONE\n"),
        ("b.txt", "", "new\n"),
    ]


def test_an_accepted_review_lets_the_agent_edit(ws, server):
    (ws / "a.txt").write_bytes(b"one\n")
    client = FakeClient(
        [call("replace", path="a.txt", old_string="one", new_string="two"), text("done")]
    )
    agent = make_agent(client, approver=ide_review_approver(lambda r: ApprovalChoice.NO, server))

    with Extension(server):
        agent.run("change it")

    assert (ws / "a.txt").read_text(encoding="utf-8") == "two\n"


def test_the_selection_goes_into_the_next_request_once(server):
    httpx.post(
        f"http://127.0.0.1:{server.port}/context",
        json={
            "active_file": "/proj/app.py",
            "cursor_position": {"line": 12, "column": 1},
            "selected_text": "def f(): pass",
        },
        headers={"Authorization": f"Bearer {server.config.token}"},
    )
    provide = ide_context_note(server)

    note = provide()

    assert "/proj/app.py" in note and "line 12" in note and "def f(): pass" in note
    assert provide() is None  # unchanged: not repeated


def test_context_providers_are_added_to_the_request():
    client = FakeClient([text("ok")])
    agent = make_agent(client)
    agent.context_providers.append(lambda: "[Editor] selection here")

    agent.run("explain")

    first_user = next(m for m in agent.messages if m.get("role") == "user")
    assert "[Editor] selection here" in str(first_user["content"])


def test_unknown_routes_are_404_and_decided_proposals_cant_flip(server):
    base = f"http://127.0.0.1:{server.port}"
    headers = {"Authorization": f"Bearer {server.config.token}"}
    proposal = server.propose("/x", "a", "b")
    httpx.post(f"{base}/diff/{proposal.proposal_id}/reject", headers=headers)

    flipped = httpx.post(f"{base}/diff/{proposal.proposal_id}/accept", headers=headers)

    assert flipped.status_code == 409 and proposal.status == "rejected"
    assert httpx.get(f"{base}/nope", headers=headers).status_code == 404
