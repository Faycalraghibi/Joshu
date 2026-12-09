"""Remote A2A agents as sub-agents (kind: remote)."""

import json

import httpx
import pytest

from joshu.core import a2a_client
from joshu.core.a2a_client import RemoteAgent
from joshu.core.config import get_config_manager
from joshu.core.subagents import discover_subagents, load_subagents

CARD_URL = "https://agents.example.com/.well-known/agent-card.json"


def write_agent(folder, name, front):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.md"
    path.write_text(f"---\n{front}\n---\n", encoding="utf-8")
    return path


def test_markdown_defines_a_remote_agent(tmp_path):
    path = write_agent(
        tmp_path,
        "deployer",
        f"kind: remote\ndescription: Deploys\nagent_card_url: {CARD_URL}\ntoken_env: DEPLOY_TOKEN",
    )

    (spec,) = load_subagents(path)

    assert spec.remote and spec.agent_card_url == CARD_URL and spec.token_env == "DEPLOY_TOKEN"
    assert spec.description == "Deploys"


def test_a_remote_agent_needs_an_http_card_url(tmp_path):
    path = write_agent(tmp_path, "bad", "kind: remote\nagent_card_url: file:///etc/passwd")

    assert load_subagents(path) == []


class FakeRemote:
    """An A2A server answering with `reply`, recording requests."""

    def __init__(self, monkeypatch, card, reply):
        self.card, self.reply, self.posts = card, reply, []
        monkeypatch.setattr(httpx, "get", self.get)
        monkeypatch.setattr(httpx, "post", self.post)

    def get(self, url, **kwargs):
        return httpx.Response(200, json=self.card, request=httpx.Request("GET", url))

    def post(self, url, json=None, headers=None, **kwargs):
        self.posts.append((url, json, headers))
        result = self.reply(json) if callable(self.reply) else self.reply
        body = {"jsonrpc": "2.0", "id": json["id"], "result": result}
        return httpx.Response(200, json=body, request=httpx.Request("POST", url))


CARD_03 = {"name": "x", "url": "https://agents.example.com/rpc", "protocolVersion": "0.3.0"}


def completed_03(text):
    return {
        "kind": "task",
        "id": "t1",
        "status": {"state": "completed"},
        "artifacts": [{"artifactId": "a", "parts": [{"kind": "text", "text": text}]}],
    }


def test_send_uses_message_send_and_returns_the_artifacts(monkeypatch):
    remote = FakeRemote(monkeypatch, CARD_03, completed_03("Deployed v2."))

    answer = RemoteAgent(CARD_URL, token="s3cret").send("deploy v2")

    assert answer == "Deployed v2."
    url, body, headers = remote.posts[0]
    assert url == "https://agents.example.com/rpc" and body["method"] == "message/send"
    assert body["params"]["message"]["parts"] == [{"kind": "text", "text": "deploy v2"}]
    assert headers["Authorization"] == "Bearer s3cret"


def test_a_1_0_agent_gets_1_0_names_and_shapes(monkeypatch):
    card = {
        "name": "x",
        "supportedInterfaces": [
            {
                "url": "https://agents.example.com/a2a",
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
    }
    reply = {
        "task": {
            "id": "t1",
            "status": {"state": "TASK_STATE_COMPLETED"},
            "artifacts": [{"artifactId": "a", "parts": [{"text": "ok"}]}],
        }
    }
    remote = FakeRemote(monkeypatch, card, reply)

    assert RemoteAgent(CARD_URL).send("hi") == "ok"
    url, body, headers = remote.posts[0]
    assert body["method"] == "SendMessage" and headers["A2A-Version"] == "1.0"
    assert body["params"]["message"]["role"] == "ROLE_USER"


def test_the_token_never_goes_to_another_host(monkeypatch):
    card = dict(CARD_03, url="https://elsewhere.example.net/rpc")
    remote = FakeRemote(monkeypatch, card, completed_03("x"))

    with pytest.raises(a2a_client.RemoteAgentError, match="not sending the token"):
        RemoteAgent(CARD_URL, token="s3cret").send("hi")
    assert remote.posts == []


def test_a_question_cancels_the_remote_task(monkeypatch):
    def reply(body):
        if body["method"] == "tasks/cancel":
            return {"kind": "task", "id": "t1", "status": {"state": "canceled"}}
        question = {"parts": [{"kind": "text", "text": "Approve deleting prod?"}]}
        return {
            "kind": "task",
            "id": "t1",
            "status": {"state": "input-required", "message": question},
        }

    remote = FakeRemote(monkeypatch, CARD_03, reply)

    answer = RemoteAgent(CARD_URL).send("clean up")

    assert "Approve deleting prod?" in answer and "canceled" in answer
    assert [b["method"] for _, b, _ in remote.posts] == ["message/send", "tasks/cancel"]
    assert remote.posts[1][1]["params"] == {"id": "t1"}


def test_failures_and_errors_are_errors(monkeypatch):
    FakeRemote(monkeypatch, CARD_03, {"kind": "task", "id": "t", "status": {"state": "failed"}})
    with pytest.raises(a2a_client.RemoteAgentError, match="failed"):
        RemoteAgent(CARD_URL).send("x")


def test_spec_needs_its_token_and_a_trusted_project(tmp_path, monkeypatch):
    project = tmp_path / "proj"
    write_agent(
        project / ".joshu" / "agents",
        "deployer",
        f"kind: remote\nagent_card_url: {CARD_URL}\ntoken_env: DEPLOY_TOKEN",
    )
    FakeRemote(monkeypatch, CARD_03, completed_03("done"))
    spec = discover_subagents(project)["deployer"]

    assert "untrusted project" in spec.call_remote("go")

    get_config_manager().set("trusted_projects", [str(project)])
    monkeypatch.delenv("DEPLOY_TOKEN", raising=False)
    assert "$DEPLOY_TOKEN" in spec.call_remote("go")

    monkeypatch.setenv("DEPLOY_TOKEN", "t")
    assert spec.call_remote("go") == "done"


def test_the_task_tool_sends_remote_agents_their_prompt(tmp_path, monkeypatch):
    from test_agent_loop import FakeClient, call, make_agent, text

    write_agent(
        tmp_path / "home" / "agents",
        "deployer",
        f"kind: remote\ndescription: Deploys\nagent_card_url: {CARD_URL}",
    )
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    remote = FakeRemote(monkeypatch, CARD_03, completed_03("Deployed."))
    client = FakeClient(
        [
            call("task", description="deploy", prompt="deploy main", agent="deployer"),
            text("It deployed."),
        ]
    )
    agent = make_agent(client, tmp_path)

    response = agent.run("deploy it")

    assert response.text == "It deployed."
    assert remote.posts[0][1]["params"]["message"]["parts"][0]["text"] == "deploy main"
    tool_result = [m for m in agent.messages if m.get("role") == "tool"][-1]
    assert "Deployed." in tool_result["content"]


def test_a_remote_agent_runs_in_the_background(tmp_path, monkeypatch):
    from test_agent_loop import FakeClient, make_agent

    write_agent(
        tmp_path / "home" / "agents",
        "deployer",
        f"kind: remote\ndescription: Deploys\nagent_card_url: {CARD_URL}",
    )
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    remote = FakeRemote(monkeypatch, CARD_03, completed_03("Deployed."))
    agent = make_agent(FakeClient([]), tmp_path)

    started = agent._start_background_task("deploy", "deploy main", "deployer")

    assert started.startswith("Started background task")
    (record,) = agent.background_tasks.values()
    assert record.done.wait(5)
    assert "Deployed." in record.result
    assert remote.posts[0][1]["params"]["message"]["parts"][0]["text"] == "deploy main"


def test_a_failing_remote_agent_reports_its_error_in_the_background(tmp_path, monkeypatch):
    from test_agent_loop import FakeClient, make_agent

    write_agent(
        tmp_path / "home" / "agents",
        "deployer",
        f"kind: remote\ndescription: Deploys\nagent_card_url: {CARD_URL}",
    )
    monkeypatch.setenv("JOSHU_HOME", str(tmp_path / "home"))
    FakeRemote(monkeypatch, CARD_03, {"kind": "task", "id": "t", "status": {"state": "failed"}})
    agent = make_agent(FakeClient([]), tmp_path)

    agent._start_background_task("deploy", "deploy main", "deployer")

    (record,) = agent.background_tasks.values()
    assert record.done.wait(5)
    assert record.result.startswith("Error: deployer:")
    assert "failed" in record.result


def test_against_joshus_own_a2a_server(monkeypatch, tmp_path):
    """The client and the server's JSON-RPC binding understand each other."""
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from joshu.a2a import jsonrpc, server
    from joshu.a2a.event_bus import ExecutionEventBus
    from joshu.a2a.executor import AgentExecutor
    from joshu.a2a.task_store import InMemoryTaskStore
    from joshu.core.llm_client import AssistantTurn

    class Model:
        model = "fake"

        def complete(self, messages, tools=None, *, on_text=None, **kwargs):
            return AssistantTurn(content="Hello from the server.")

    executor = AgentExecutor(
        task_store=InMemoryTaskStore(),
        event_bus=ExecutionEventBus(),
        client_factory=lambda s: Model(),
    )
    monkeypatch.setattr(server, "get_agent_executor", lambda: executor)
    monkeypatch.setattr(jsonrpc, "_handler", None)
    monkeypatch.setenv("JOSHU_A2A_TOKEN", "tok")
    monkeypatch.chdir(tmp_path)

    with TestClient(server.app) as http:
        monkeypatch.setattr(httpx, "get", lambda url, **k: http.get(url))
        monkeypatch.setattr(
            httpx,
            "post",
            lambda url, json=None, headers=None, **k: http.post(url, json=json, headers=headers),
        )
        agent = RemoteAgent("http://testserver/.well-known/agent-card.json", token="tok")

        assert agent.send("say hello") == "Hello from the server."
        assert json.loads(json.dumps(agent.card()))["preferredTransport"] == "JSONRPC"
