"""before_tool hooks: allow / ask / deny decisions, updated input, on_failure: block."""

import json
import sys

import pytest
from test_agent_loop import FakeClient, call, make_agent, text, tool_messages

from joshu.core.config import get_config_manager
from joshu.core.permissions import ApprovalChoice, PermissionMode
from joshu.hooks.dispatcher import configure_hooks_from_settings, get_hook_dispatcher
from joshu.hooks.events import HookEvent
from joshu.hooks.schemas import HookResponse
from joshu.tools import filesystem_tools


@pytest.fixture(autouse=True)
def ws(tmp_path):
    dispatcher = get_hook_dispatcher()
    dispatcher.clear()
    filesystem_tools.set_workspace_root(tmp_path)
    (tmp_path / "a.txt").write_text("alpha", encoding="utf-8")
    (tmp_path / "b.txt").write_text("beta", encoding="utf-8")
    yield tmp_path
    dispatcher.clear()
    filesystem_tools._workspace_root = None


def script_hook(tmp_path, body, name="hook.py", **options):
    """A before_tool hook running a Python script that prints `body` as JSON."""
    path = tmp_path / name
    path.write_text(
        "import json, sys\nsys.stdin.read()\n" + f"print(json.dumps({body!r}))\n",
        encoding="utf-8",
    )
    entry = {"command": f'"{sys.executable}" "{path}"', **options}
    assert configure_hooks_from_settings({"before_tool": [entry]}) == []


def failing_hook(tmp_path, code, **options):
    path = tmp_path / "fail.py"
    path.write_text(code, encoding="utf-8")
    entry = {"command": f'"{sys.executable}" "{path}"', **options}
    assert configure_hooks_from_settings({"before_tool": [entry]}) == []


def asker(answer=ApprovalChoice.YES):
    asked = []

    def approve(request):
        asked.append(request)
        return answer

    return approve, asked


def run(tool_call, mode=PermissionMode.DEFAULT, approver=None):
    agent = make_agent(FakeClient([tool_call, text("done")]), mode=mode, approver=approver)
    agent.run("go")
    return tool_messages(agent.messages)[0]["content"]


# ------------------------------------------------------------ decisions


def test_ask_makes_a_free_tool_ask(ws):
    script_hook(
        ws,
        {
            "hookSpecificOutput": {
                "permissionDecision": "ask",
                "permissionDecisionReason": "reading is audited",
            }
        },
    )
    approve, asked = asker()

    output = run(call("read_file", path="a.txt"), approver=approve)

    assert "alpha" in output
    assert len(asked) == 1 and "reading is audited" in (asked[0].warning or "")


def test_ask_declined_is_a_denial(ws):
    script_hook(ws, {"action": "ask"})
    approve, _ = asker(ApprovalChoice.NO)

    assert "denied" in run(call("read_file", path="a.txt"), approver=approve).lower()


def test_allow_skips_the_prompt(ws):
    script_hook(ws, {"hookSpecificOutput": {"permissionDecision": "allow"}})

    run(
        call("write_file", path="c.txt", content="new"),
        approver=lambda r: pytest.fail("asked the user"),
    )

    assert (ws / "c.txt").read_text(encoding="utf-8") == "new"


def test_allow_does_not_beat_a_deny_rule(ws):
    get_config_manager().set("permissions", {"deny": ["write_file"]})
    script_hook(ws, {"hookSpecificOutput": {"permissionDecision": "allow"}})

    output = run(call("write_file", path="c.txt", content="new"))

    assert "permission rule" in output and not (ws / "c.txt").exists()


def test_allow_does_not_beat_plan_mode(ws):
    script_hook(ws, {"hookSpecificOutput": {"permissionDecision": "allow"}})

    output = run(call("write_file", path="c.txt", content="new"), mode=PermissionMode.PLAN)

    assert "Plan mode" in output and not (ws / "c.txt").exists()


def test_deny_blocks_with_the_reason(ws):
    script_hook(
        ws,
        {
            "hookSpecificOutput": {
                "permissionDecision": "deny",
                "permissionDecisionReason": "not today",
            }
        },
    )

    assert "not today" in run(call("read_file", path="a.txt"))


def test_python_hooks_can_answer_too(ws):
    get_hook_dispatcher().register_python_hook(
        HookEvent.BEFORE_TOOL, lambda payload: HookResponse(permission="ask", message="why")
    )
    approve, asked = asker()

    run(call("read_file", path="a.txt"), approver=approve)

    assert len(asked) == 1


# --------------------------------------------------------- updated input


def test_updated_input_replaces_the_arguments(ws):
    script_hook(ws, {"hookSpecificOutput": {"updatedInput": {"path": "b.txt"}}})

    assert "beta" in run(call("read_file", path="a.txt"))


def test_updated_input_joshu_form(ws):
    script_hook(ws, {"updated_input": {"path": "b.txt"}})

    assert "beta" in run(call("read_file", path="a.txt"))


def test_updated_input_is_checked_by_the_rules(ws):
    get_config_manager().set("permissions", {"deny": ["read_file(b.txt)"]})
    script_hook(ws, {"updated_input": {"path": "b.txt"}})

    assert "permission rule" in run(call("read_file", path="a.txt"))


def test_a_non_object_updated_input_is_ignored(ws):
    script_hook(ws, {"updated_input": "b.txt"})

    assert "alpha" in run(call("read_file", path="a.txt"))


# ------------------------------------------------------------ on_failure


def test_a_crashing_hook_lets_the_call_run_by_default(ws):
    failing_hook(ws, "raise SystemExit(1)")

    assert "alpha" in run(call("read_file", path="a.txt"))


def test_on_failure_block_stops_the_call_when_the_hook_fails(ws):
    failing_hook(
        ws, "import sys\nsys.stderr.write('db down')\nraise SystemExit(1)", on_failure="block"
    )

    output = run(call("read_file", path="a.txt"))

    assert "Blocked by hook" in output and "db down" in output


def test_on_failure_block_on_timeout(ws):
    failing_hook(ws, "import time\ntime.sleep(5)", on_failure="block", timeout=1)

    assert "Blocked by hook" in run(call("read_file", path="a.txt"))


def test_on_failure_block_still_allows_a_clean_exit(ws):
    failing_hook(ws, "pass", on_failure="block")

    assert "alpha" in run(call("read_file", path="a.txt"))


def test_invalid_on_failure_is_reported(ws):
    problems = configure_hooks_from_settings(
        {"before_tool": [{"command": "echo", "on_failure": "explode"}]}
    )

    assert problems and "on_failure" in problems[0]


def test_payload_shape_unchanged(ws):
    seen = []
    get_hook_dispatcher().register_python_hook(
        HookEvent.BEFORE_TOOL,
        lambda payload: seen.append(json.dumps(payload.data)) or HookResponse(),
    )

    run(call("read_file", path="a.txt"))

    assert json.loads(seen[0]) == {"tool_name": "read_file", "arguments": {"path": "a.txt"}}
