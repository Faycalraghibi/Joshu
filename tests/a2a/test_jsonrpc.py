"""The A2A JSON-RPC binding: 0.3 and 1.0 method names over the same executor."""

import json

import pytest

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from joshu.a2a import jsonrpc, server  # noqa: E402
from joshu.a2a.event_bus import ExecutionEventBus  # noqa: E402
from joshu.a2a.executor import AgentExecutor  # noqa: E402
from joshu.a2a.task_store import InMemoryTaskStore  # noqa: E402
from joshu.core.llm_client import AssistantTurn, ToolCall  # noqa: E402
from joshu.tools import filesystem_tools  # noqa: E402


class FakeClient:
    """Scripted model (as in test_agent_execution)."""

    model = "fake"

    def __init__(self, turns):
        self.turns = turns

    def complete(self, messages, tools=None, *, on_text=None, **kwargs):
        turn = self.turns.pop(0)
        if on_text and turn.content:
            on_text(turn.content)
        return turn


def call(name, call_id="c1", **arguments):
    return AssistantTurn(content="", tool_calls=[ToolCall(call_id, name, json.dumps(arguments))])


def text(content):
    return AssistantTurn(content=content)


@pytest.fixture(autouse=True)
def reset_workspace():
    yield
    filesystem_tools._workspace_root = None


AUTH = {"Authorization": "Bearer t"}


@pytest.fixture
def rpc(monkeypatch, tmp_path):
    """A client for POST /, the model scripted by `script.turns`."""
    script = type("Script", (), {"turns": []})()
    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
        client_factory=lambda settings: FakeClient(script.turns),
    )
    monkeypatch.setattr(server, "get_agent_executor", lambda: executor)
    monkeypatch.setattr(jsonrpc, "_handler", None)
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "t")

    with TestClient(server.app) as client:  # one event loop for the whole test

        def send(method, params, request_id=1):
            body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            return client.post("/", json=body, headers=AUTH)

        send.script = script
        send.client = client
        send.workspace = tmp_path
        yield send


def message(text_, family="0.3", task_id=None, **metadata):
    msg = {"messageId": "m1", "role": "user" if family == "0.3" else "ROLE_USER"}
    msg["parts"] = [{"kind": "text", "text": text_} if family == "0.3" else {"text": text_}]
    if task_id:
        msg["taskId"] = task_id
    params = {"message": msg}
    if metadata:
        params["metadata"] = metadata
    return params


def stream_items(response):
    return [
        json.loads(line[len("data: ") :])
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


def test_message_send_runs_the_task_to_the_end(rpc):
    (rpc.workspace / "a.txt").write_text("hello from a", encoding="utf-8")
    rpc.script.turns = [call("read_file", path="a.txt"), text("It says hello.")]

    reply = rpc(
        "message/send",
        message("read a.txt", target_directory=str(rpc.workspace), approval_mode="plan"),
    )

    body = reply.json()
    assert body["id"] == 1 and "error" not in body
    task = body["result"]
    assert task["kind"] == "task" and task["status"]["state"] == "completed"
    assert task["artifacts"][0]["parts"] == [{"kind": "text", "text": "It says hello."}]

    got = rpc("tasks/get", {"id": task["id"]}, request_id=2).json()["result"]
    assert got["status"]["state"] == "completed" and got["artifacts"] == task["artifacts"]


def test_version_1_names_answer_in_version_1_shapes(rpc):
    rpc.script.turns = [text("Done.")]

    task = rpc(
        "SendMessage", message("hi", family="1.0", target_directory=str(rpc.workspace))
    ).json()["result"]["task"]

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "kind" not in task and task["artifacts"][0]["parts"] == [{"text": "Done."}]
    got = rpc("GetTask", {"id": task["id"]}).json()["result"]
    assert got["status"]["state"] == "TASK_STATE_COMPLETED"


def test_an_approval_pauses_the_task_and_a_reply_answers_it(rpc):
    rpc.script.turns = [call("write_file", path="new.txt", content="hello"), text("written")]

    paused = rpc("message/send", message("write it", target_directory=str(rpc.workspace))).json()[
        "result"
    ]

    assert paused["status"]["state"] == "input-required"
    question = paused["status"]["message"]["parts"]
    assert "write_file" in question[0]["text"]
    assert question[1]["data"]["tool_name"] == "write_file"
    assert not (rpc.workspace / "new.txt").exists()

    done = rpc("message/send", message("yes", task_id=paused["id"]), request_id=2).json()["result"]

    assert done["status"]["state"] == "completed"
    assert (rpc.workspace / "new.txt").read_text(encoding="utf-8") == "hello"


def test_stop_cancels_the_task(rpc):
    rpc.script.turns = [call("write_file", path="new.txt", content="x"), text("never")]
    paused = rpc("message/send", message("write it", target_directory=str(rpc.workspace))).json()[
        "result"
    ]

    ended = rpc("message/send", message("stop", task_id=paused["id"]), request_id=2).json()[
        "result"
    ]

    assert ended["status"]["state"] == "canceled"
    assert not (rpc.workspace / "new.txt").exists()


def test_message_stream_sends_the_task_then_updates_until_it_ends(rpc):
    (rpc.workspace / "a.txt").write_text("hello", encoding="utf-8")
    rpc.script.turns = [call("read_file", path="a.txt"), text("It says hello.")]

    response = rpc(
        "message/stream",
        message("read a.txt", target_directory=str(rpc.workspace), approval_mode="plan"),
    )

    assert response.headers["content-type"].startswith("text/event-stream")
    results = [item["result"] for item in stream_items(response)]
    assert results[0]["kind"] == "task"
    assert any(r.get("kind") == "status-update" and "read_file" in json.dumps(r) for r in results)
    artifact = [r for r in results if r.get("kind") == "artifact-update"]
    assert artifact[0]["artifact"]["parts"][0]["text"] == "It says hello."
    assert results[-1]["kind"] == "status-update" and results[-1]["final"] is True
    assert results[-1]["status"]["state"] == "completed"
    assert all(not r.get("final") for r in results[:-1])


def test_streaming_1_0_wraps_each_item(rpc):
    rpc.script.turns = [text("Done.")]

    response = rpc(
        "SendStreamingMessage", message("hi", family="1.0", target_directory=str(rpc.workspace))
    )

    results = [item["result"] for item in stream_items(response)]
    assert set(results[0]) == {"task"}
    assert {"artifactUpdate"} in [set(r) for r in results]
    assert results[-1]["statusUpdate"]["status"]["state"] == "TASK_STATE_COMPLETED"


def test_stream_stops_at_an_approval_and_a_streamed_reply_continues(rpc):
    rpc.script.turns = [call("write_file", path="new.txt", content="hello"), text("written")]

    first = [
        i["result"]
        for i in stream_items(
            rpc("message/stream", message("write", target_directory=str(rpc.workspace)))
        )
    ]
    assert first[-1]["status"]["state"] == "input-required" and first[-1]["final"] is True
    task_id = first[0]["id"]

    rest = [
        i["result"]
        for i in stream_items(
            rpc("message/stream", message("always", task_id=task_id), request_id=2)
        )
    ]

    assert rest[-1]["status"]["state"] == "completed"
    assert (rpc.workspace / "new.txt").exists()


def test_tasks_cancel(rpc):
    rpc.script.turns = [call("write_file", path="new.txt", content="x"), text("never")]
    paused = rpc("message/send", message("write", target_directory=str(rpc.workspace))).json()[
        "result"
    ]

    canceled = rpc("tasks/cancel", {"id": paused["id"]}, request_id=2).json()["result"]
    again = rpc("tasks/cancel", {"id": paused["id"]}, request_id=3).json()

    assert canceled["status"]["state"] == "canceled"
    assert again["error"]["code"] == jsonrpc.TASK_NOT_CANCELABLE


@pytest.mark.parametrize(
    "body, code",
    [
        ({"jsonrpc": "2.0", "id": 1, "method": "nope", "params": {}}, jsonrpc.METHOD_NOT_FOUND),
        ({"jsonrpc": "1.0", "id": 1, "method": "tasks/get"}, jsonrpc.INVALID_REQUEST),
        (
            {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "missing"}},
            jsonrpc.TASK_NOT_FOUND,
        ),
        (
            {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {}},
            jsonrpc.INVALID_PARAMS,
        ),
        (
            {"jsonrpc": "2.0", "id": 1, "method": "message/stream", "params": {}},
            jsonrpc.INVALID_PARAMS,
        ),
    ],
)
def test_errors(rpc, body, code):
    reply = rpc.client.post("/", json=body, headers=AUTH)

    assert reply.status_code == 200 and reply.json()["error"]["code"] == code


def test_a_reply_that_is_not_an_answer(rpc):
    rpc.script.turns = [call("write_file", path="new.txt", content="x"), text("never")]
    paused = rpc("message/send", message("write", target_directory=str(rpc.workspace))).json()[
        "result"
    ]

    reply = rpc("message/send", message("maybe later?", task_id=paused["id"]), request_id=2).json()

    assert reply["error"]["code"] == jsonrpc.INVALID_PARAMS
    rpc("message/send", message("stop", task_id=paused["id"]), request_id=3)


def test_needs_the_token(rpc):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "x"}}

    assert rpc.client.post("/", json=body).status_code == 401


def test_agent_card_is_an_a2a_card(rpc):
    card = rpc.client.get("/.well-known/agent-card.json").json()

    assert card["url"].startswith("http://testserver")
    assert card["preferredTransport"] == "JSONRPC" and card["protocolVersion"] == "0.3.0"
    assert card["capabilities"]["streaming"] is True
    assert card["skills"] and card["securitySchemes"]["bearer"]["scheme"] == "bearer"
