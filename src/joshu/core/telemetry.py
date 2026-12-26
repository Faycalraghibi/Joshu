"""
OpenTelemetry export (optional: pip install "joshu[otel]").

On when OTEL_EXPORTER_OTLP_ENDPOINT or the `telemetry_otlp_endpoint` setting
is set and the OpenTelemetry SDK is installed; otherwise nothing is imported
and every call here does nothing.

What is sent:
- a span per model call (`joshu.model`) and tool call (`joshu.tool`), from
  the agent's trace, with the session id, request number and details
  (tokens, finish reason, success)
- metrics: `joshu.tokens` (by type and model), `joshu.cost.usd`,
  `joshu.<kind>.duration` (seconds) and `joshu.permission.decisions`
  (by tool and decision: allow / deny)

Prompts, file contents and tool arguments are not sent.
OTEL_EXPORTER_OTLP_PROTOCOL picks grpc or http/protobuf (the default).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_instance: Optional["Telemetry"] = None
_checked = False


class Telemetry:
    """Tracer and meter for Joshu's own providers (the global ones are left alone)."""

    def __init__(self, tracer_provider: Any, meter_provider: Any) -> None:
        self.tracer_provider = tracer_provider
        self.meter_provider = meter_provider
        self.tracer = tracer_provider.get_tracer("joshu")
        meter = meter_provider.get_meter("joshu")
        self.meter = meter
        self.tokens = meter.create_counter("joshu.tokens", unit="{token}")
        self.cost = meter.create_counter("joshu.cost.usd", unit="USD")
        self.decisions = meter.create_counter("joshu.permission.decisions")
        self._durations: Dict[str, Any] = {}

    def record(self, entry: Dict[str, Any], session_id: str) -> None:
        """One trace entry (joshu.core.agent_conversation._trace_event)."""
        kind = str(entry.get("kind", "event"))
        seconds = float(entry.get("seconds") or 0.0)
        end = time.time_ns()
        attributes: Dict[str, Any] = {"joshu.session_id": session_id}
        for key, value in entry.items():
            if key in ("kind", "at", "seconds") or value is None:
                continue
            if isinstance(value, (bool, int, float, str)):
                attributes[f"joshu.{key}"] = value
        span = self.tracer.start_span(
            f"joshu.{kind}", start_time=end - int(seconds * 1e9), attributes=attributes
        )
        span.end(end_time=end)

        histogram = self._durations.get(kind)
        if histogram is None:
            histogram = self.meter.create_histogram(f"joshu.{kind}.duration", unit="s")
            self._durations[kind] = histogram
        histogram.record(seconds, {"name": str(entry.get("name", ""))})
        if kind == "model":
            model = str(entry.get("name", ""))
            for key, kind_name in (("prompt_tokens", "input"), ("completion_tokens", "output")):
                count = int(entry.get(key) or 0)
                if count:
                    self.tokens.add(count, {"type": kind_name, "model": model})

    def add_cost(self, usd: float, model: str) -> None:
        if usd > 0:
            self.cost.add(usd, {"model": model})

    def permission(self, tool: str, allowed: bool) -> None:
        self.decisions.add(1, {"tool": tool, "decision": "allow" if allowed else "deny"})

    def shutdown(self) -> None:
        for provider in (self.tracer_provider, self.meter_provider):
            try:
                provider.shutdown()
            except Exception as e:  # exporting at exit must never fail the run
                logger.debug(f"Telemetry shutdown: {e}")


def _endpoint() -> str:
    env = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "")
    if env:
        return env
    try:
        from joshu.core.config import get_config_manager

        return str(get_config_manager().get("telemetry_otlp_endpoint", "") or "")
    except Exception:
        return ""


def _exporters(endpoint: str) -> tuple:
    """OTLP span and metric exporters for the endpoint (grpc or http/protobuf)."""
    protocol = os.getenv("OTEL_EXPORTER_OTLP_PROTOCOL", "http/protobuf")
    base = endpoint.rstrip("/")
    if protocol.startswith("http"):
        try:
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
                OTLPMetricExporter,
            )
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import (
                OTLPSpanExporter,
            )

            return (
                OTLPSpanExporter(endpoint=f"{base}/v1/traces"),
                OTLPMetricExporter(endpoint=f"{base}/v1/metrics"),
            )
        except ImportError:
            logger.info("OTLP over HTTP isn't installed; using gRPC")
    from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import (
        OTLPMetricExporter as GrpcMetricExporter,
    )
    from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
        OTLPSpanExporter as GrpcSpanExporter,
    )

    return GrpcSpanExporter(endpoint=base), GrpcMetricExporter(endpoint=base)


def _build(span_exporter: Any, metric_reader: Any = None, metric_exporter: Any = None) -> Telemetry:
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

    from joshu._version import __version__

    resource = Resource.create(
        {"service.name": os.getenv("OTEL_SERVICE_NAME", "joshu"), "service.version": __version__}
    )
    tracer_provider = TracerProvider(resource=resource)
    processor = (
        SimpleSpanProcessor(span_exporter)
        if metric_exporter is None
        else BatchSpanProcessor(span_exporter)
    )
    tracer_provider.add_span_processor(processor)
    if metric_reader is None:
        metric_reader = PeriodicExportingMetricReader(metric_exporter)
    meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    return Telemetry(tracer_provider, meter_provider)


def get_telemetry() -> Optional[Telemetry]:
    """The exporter, set up on first use; None when telemetry is off."""
    global _instance, _checked
    if _checked:
        return _instance
    with _lock:
        if _checked:
            return _instance
        _checked = True
        endpoint = _endpoint()
        if not endpoint:
            return None
        try:
            span_exporter, metric_exporter = _exporters(endpoint)
            _instance = _build(span_exporter, metric_exporter=metric_exporter)
            import atexit

            atexit.register(_instance.shutdown)
            logger.info(f"OpenTelemetry export to {endpoint}")
        except ImportError:
            logger.warning(
                'Telemetry endpoint set but OpenTelemetry isn\'t installed: pip install "joshu[otel]"'
            )
        except Exception as e:
            logger.warning(f"Could not set up OpenTelemetry export: {e}")
        return _instance


def configure_for_tests(span_exporter: Any, metric_reader: Any) -> None:
    """Export to in-memory exporters (tests)."""
    global _instance, _checked
    with _lock:
        _instance = _build(span_exporter, metric_reader=metric_reader)
        _checked = True


def reset() -> None:
    """Forget the exporter; the next get_telemetry() checks the settings again."""
    global _instance, _checked
    with _lock:
        _instance, _checked = None, False
