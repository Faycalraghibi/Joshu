"""OpenTelemetry export: spans and metrics from the agent's trace, permission decisions."""

import pytest
from test_agent_loop import FakeClient, call, make_agent, text, workspace  # noqa: F401

pytest.importorskip("opentelemetry.sdk")

from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from joshu.core import telemetry  # noqa: E402
from joshu.core.permissions import PermissionManager, PermissionRules  # noqa: E402


@pytest.fixture
def exported():
    spans, metrics = InMemorySpanExporter(), InMemoryMetricReader()
    telemetry.configure_for_tests(spans, metrics)
    yield spans, metrics
    telemetry.reset()


def metric_names(reader):
    data = reader.get_metrics_data()
    return {
        m.name: m
        for rm in (data.resource_metrics if data else [])
        for sm in rm.scope_metrics
        for m in sm.metrics
    }


def test_model_calls_and_tools_become_spans_and_token_metrics(workspace, exported):  # noqa: F811
    spans, metrics = exported
    (workspace / "a.txt").write_text("hi", encoding="utf-8")
    answer = text("done")
    answer.usage = {"prompt_tokens": 10, "completion_tokens": 3}
    client = FakeClient([call("read_file", path="a.txt"), answer])

    agent = make_agent(client)
    agent.run("read a.txt")

    names = [s.name for s in spans.get_finished_spans()]
    assert names.count("joshu.model") == 2 and "joshu.tool" in names
    tool = next(s for s in spans.get_finished_spans() if s.name == "joshu.tool")
    assert tool.attributes["joshu.name"] == "read_file"
    assert tool.attributes["joshu.success"] is True
    assert tool.attributes["joshu.session_id"] == agent.session_id
    assert "joshu.tokens" in metric_names(metrics)


def test_permission_decisions_are_counted(exported):
    spans, metrics = exported
    manager = PermissionManager(approver=None, rules=PermissionRules.from_config({}))

    manager.check("write_file", {"path": "a.py"}, True)

    decisions = metric_names(metrics)["joshu.permission.decisions"]
    point = decisions.data.data_points[0]
    assert point.attributes["decision"] == "deny"
    assert point.attributes["tool"] == "write_file"


def test_nothing_is_set_up_without_an_endpoint(monkeypatch):
    telemetry.reset()
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    assert telemetry.get_telemetry() is None
