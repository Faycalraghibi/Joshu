"""permission_request and after_tool_failure events; hooks that POST to a URL."""

import http.server
import json
import threading

import pytest
from test_agent_loop import FakeClient, call, make_agent, text, tool_messages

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
    yield tmp_path
    dispatcher.clear()
    filesystem_tools._workspace_root = None


def python_hook(event, answer):
    seen = []

    def handler(payload):
        seen.append(dict(payload.data))
        return answer

    get_hook_dispatcher().register_python_hook(event, handler)
    return seen


def run(tool_call, approver=None, mode=PermissionMode.DEFAULT):
    agent = make_agent(FakeClient([tool_call, text("done")]), mode=mode, approver=approver)
    agent.run("go")
    return tool_messages(agent.messages)[0]["content"]


# ------------------------------------------------------ permission_request


def test_permission_request_can_approve_for_the_user(ws):
    seen = python_hook(HookEvent.PERMISSION_REQUEST, HookResponse(permission="allow"))

    run(
        call("write_file", path="b.txt", content="new"),
        approver=lambda r: pytest.fail("asked the user"),
    )

    assert (ws / "b.txt").read_text(encoding="utf-8") == "new"
    assert seen[0]["tool_name"] == "write_file" and seen[0]["arguments"]["path"] == "b.txt"


def test_permission_request_can_deny(ws):
    python_hook(HookEvent.PERMISSION_REQUEST, HookResponse(action="block", message="no writes"))

    output = run(
        call("write_file", path="b.txt", content="new"),
        approver=lambda r: pytest.fail("asked the user"),
    )

    assert "no writes" in output and not (ws / "b.txt").exists()


def test_permission_request_without_an_answer_asks_the_user(ws):
    python_hook(HookEvent.PERMISSION_REQUEST, HookResponse())
    asked = []

    run(
        call("write_file", path="b.txt", content="new"),
        approver=lambda r: asked.append(r) or ApprovalChoice.YES,
    )

    assert len(asked) == 1


def test_permission_request_fires_only_when_a_prompt_would_show(ws):
    seen = python_hook(HookEvent.PERMISSION_REQUEST, HookResponse())

    run(call("read_file", path="a.txt"))

    assert seen == []


def test_claude_permission_request_output():
    response = HookResponse.from_dict(
        {"hookSpecificOutput": {"decision": {"behavior": "deny", "message": "nope"}}}
    )
    assert response.action == "block" and response.message == "nope"
    allowed = HookResponse.from_dict({"hookSpecificOutput": {"decision": {"behavior": "allow"}}})
    assert allowed.permission == "allow"


# ------------------------------------------------------ after_tool_failure


def test_after_tool_failure_fires_on_failure_and_adds_context(ws):
    seen = python_hook(
        HookEvent.AFTER_TOOL_FAILURE,
        HookResponse(additional_context="Hint: the file is in src/."),
    )

    output = run(call("read_file", path="missing.txt"))

    assert seen and seen[0]["tool_name"] == "read_file" and seen[0]["error"]
    assert "Hint: the file is in src/." in output


def test_after_tool_failure_not_on_success(ws):
    seen = python_hook(HookEvent.AFTER_TOOL_FAILURE, HookResponse())

    run(call("read_file", path="a.txt"))

    assert seen == []


def test_new_events_configurable_with_claude_names():
    problems = configure_hooks_from_settings(
        {"permission_request": ["echo"], "after_tool_failure": ["echo"]}
    )
    assert problems == []
    from joshu.core.claude_compat import EVENT_NAMES

    assert EVENT_NAMES["permission_request"] == "PermissionRequest"
    assert EVENT_NAMES["after_tool_failure"] == "PostToolUseFailure"


# ------------------------------------------------------------- http hooks


@pytest.fixture
def server():
    """A hook server: records requests, answers with `server.answer`."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            state.requests.append(
                (dict(self.headers), json.loads(self.rfile.read(length) or b"{}"))
            )
            status, body = state.answer
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    class State:
        requests: list = []
        answer = (200, {})

    state = State()
    state.requests = []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{httpd.server_address[1]}/hook"
    yield state
    httpd.shutdown()


def test_http_hook_gets_the_payload_and_can_block(ws, server, monkeypatch):
    monkeypatch.setenv("HOOK_TOKEN", "s3cret")
    server.answer = (200, {"action": "block", "message": "policy says no"})
    assert (
        configure_hooks_from_settings(
            {
                "before_tool": [
                    {"url": server.url, "headers": {"Authorization": "Bearer ${HOOK_TOKEN}"}}
                ]
            }
        )
        == []
    )

    output = run(call("read_file", path="a.txt"))

    assert "policy says no" in output
    headers, body = server.requests[0]
    assert headers["Authorization"] == "Bearer s3cret"
    assert body["data"]["tool_name"] == "read_file" and body["tool_name"] == "Read"
    assert body["hook_event_name"] == "PreToolUse"


def test_http_hook_allow_runs(ws, server):
    server.answer = (200, {})
    configure_hooks_from_settings({"before_tool": [{"url": server.url}]})

    assert "alpha" in run(call("read_file", path="a.txt"))


def test_http_hook_error_status_is_a_failure(ws, server):
    server.answer = (500, {"error": "down"})
    configure_hooks_from_settings({"before_tool": [{"url": server.url, "on_failure": "block"}]})

    assert "Blocked by hook" in run(call("read_file", path="a.txt"))


def test_http_hook_error_is_ignored_by_default(ws, server):
    server.answer = (500, {"error": "down"})
    configure_hooks_from_settings({"before_tool": [{"url": server.url}]})

    assert "alpha" in run(call("read_file", path="a.txt"))


def test_http_hook_unreachable_with_block(ws):
    configure_hooks_from_settings(
        {"before_tool": [{"url": "http://127.0.0.1:9/none", "on_failure": "block", "timeout": 2}]}
    )

    assert "Blocked by hook" in run(call("read_file", path="a.txt"))


def test_http_hook_needs_http_or_https():
    problems = configure_hooks_from_settings({"before_tool": [{"url": "file:///etc/passwd"}]})

    assert problems and "url" in problems[0]


def test_claude_http_hooks_and_new_events_from_hooks_json(tmp_path):
    from joshu.core.claude_compat import read_hooks_data

    hooks = read_hooks_data(
        {
            "hooks": {
                "PermissionRequest": [
                    {
                        "matcher": "Bash",
                        "hooks": [
                            {"type": "http", "url": "https://x.test/h", "headers": {"A": "b"}}
                        ],
                    }
                ],
                "PostToolUseFailure": [{"hooks": [{"type": "command", "command": "echo"}]}],
            }
        },
        tmp_path,
    )

    assert hooks["permission_request"] == [
        {"url": "https://x.test/h", "headers": {"A": "b"}, "matcher": "Bash"}
    ]
    assert hooks["after_tool_failure"] == [{"command": "echo"}]
