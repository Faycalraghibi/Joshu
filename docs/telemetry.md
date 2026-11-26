# Telemetry (OpenTelemetry)

Joshu can send traces and metrics to any OpenTelemetry collector (Grafana,
Honeycomb, Datadog, Jaeger, ...). It is off unless you set an endpoint, and it
never sends prompts, file contents or tool arguments.

```bash
pip install "joshu[otel]"
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
joshu
```

Or set `telemetry_otlp_endpoint: http://localhost:4318` in the config. The
standard variables apply: `OTEL_EXPORTER_OTLP_PROTOCOL` (`http/protobuf`, the
default, or `grpc`) and `OTEL_SERVICE_NAME` (default `joshu`).

## What is sent

Spans, one per entry of the agent's trace (`joshu trace`):

| Span | Attributes |
|---|---|
| `joshu.model` | `joshu.name` (model), `joshu.prompt_tokens`, `joshu.completion_tokens`, `joshu.thinking`, `joshu.tool_calls`, `joshu.finish_reason` |
| `joshu.tool` | `joshu.name` (tool), `joshu.success` |

Every span has `joshu.session_id` and `joshu.request` (the request number in
the session).

Metrics:

| Metric | Attributes |
|---|---|
| `joshu.tokens` | `type` (`input` / `output`), `model` |
| `joshu.cost.usd` | `model` |
| `joshu.model.duration`, `joshu.tool.duration` (seconds) | `name` |
| `joshu.permission.decisions` | `tool`, `decision` (`allow` / `deny`) |
