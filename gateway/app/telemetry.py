"""OpenTelemetry traces and metrics over OTLP/HTTP (ticket #79). Off unless an endpoint is configured.

One trace per request: a root span (`gateway.request`) with one child per graph node, stamped with the same ids the
gateway puts on its own spans and logs (`gateway.run_id`, `gateway.span_id`, policy version, model, provider), plus the
Sentry trace id when Sentry is on. Traces are built from the finished span record, after the response, so telemetry can
never slow or fail a request, and a prompt or reply is never an attribute.

Metrics: request count, latency, fallbacks, tokens, cost, and gauges for requests in flight (the gateway has no queue; in
flight is the depth that matters), open circuits, active kill switches and how long ago the control plane last completed.

The SDK is an optional install (`uv sync --extra otel`). Without it, or without an endpoint, `init_telemetry` returns None.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from typing import Any

from .config import Settings
from .events import SpanEvent

log = logging.getLogger("gateway.telemetry")

SERVICE = "llm-gateway"


class Telemetry:
    def __init__(self, tracer_provider: Any, meter_provider: Any, *, inflight: Callable[[], int], open_circuits: Callable[[], int],
                 flags_on: Callable[[], int], jobs_queued: Callable[[], int] = lambda: 0) -> None:
        self._tp, self._mp = tracer_provider, meter_provider
        self._tracer = tracer_provider.get_tracer(SERVICE)
        meter = meter_provider.get_meter(SERVICE)
        self._requests = meter.create_counter("gateway.requests", description="requests handled")
        self._duration = meter.create_histogram("gateway.request.duration", unit="ms", description="request latency")
        self._fallbacks = meter.create_counter("gateway.fallbacks", description="requests that needed more than one attempt")
        self._tokens = meter.create_counter("gateway.tokens", description="tokens used")
        self._cost = meter.create_counter("gateway.cost", unit="USD", description="list-price cost of requests")
        self.cp_lag_s: float | None = None  # set by the control plane watcher
        meter.create_observable_gauge("gateway.inflight", callbacks=[lambda _o: [self._obs(inflight())]], description="requests in flight")
        meter.create_observable_gauge("gateway.circuits.open", callbacks=[lambda _o: [self._obs(open_circuits())]], description="open circuits")
        meter.create_observable_gauge("gateway.flags.active", callbacks=[lambda _o: [self._obs(flags_on())]], description="kill switches that are on")
        meter.create_observable_gauge("gateway.jobs.queued", callbacks=[lambda _o: [self._obs(jobs_queued())]], description="async jobs waiting for a worker (queue depth)")
        meter.create_observable_gauge("gateway.control_plane.lag", unit="s", callbacks=[self._cp_lag],
                                      description="seconds since the control plane last completed a run")

    @staticmethod
    def _obs(value: float) -> Any:
        from opentelemetry.metrics import Observation

        return Observation(value)

    def _cp_lag(self, _options: Any) -> list[Any]:
        return [self._obs(self.cp_lag_s)] if self.cp_lag_s is not None else []

    def record(self, span: SpanEvent) -> None:
        """Export one finished request. Never raises."""
        try:
            self._record(span)
        except Exception:
            log.debug("telemetry record failed", exc_info=True)

    def _record(self, e: SpanEvent) -> None:
        from opentelemetry import trace

        end_ns = time.time_ns()
        total_ns = int((e.latency_ms or 0.0) * 1e6)
        start_ns = end_ns - total_ns
        attrs: dict[str, Any] = {
            "gateway.run_id": e.run_id, "gateway.span_id": e.span_id, "gateway.policy_version": e.policy_version or 0,
            "gateway.task_type": e.task_type or "", "gateway.origin": e.origin, "gateway.attempts": e.attempt_count,
            "gateway.fell_back": e.fell_back, "gateway.route_reason": (e.route_reason or "")[:200],
            "gen_ai.system": e.provider or "", "gen_ai.response.model": e.model or "",
        }
        if e.prompt_tokens is not None:
            attrs["gen_ai.usage.input_tokens"] = e.prompt_tokens
        if e.completion_tokens is not None:
            attrs["gen_ai.usage.output_tokens"] = e.completion_tokens
        if e.error_class:
            attrs["error.type"] = e.error_class
        sentry_trace = _sentry_trace_id()
        if sentry_trace:
            attrs["sentry.trace_id"] = sentry_trace
        root = self._tracer.start_span("gateway.request", kind=trace.SpanKind.SERVER, start_time=start_ns, attributes=attrs)
        ctx = trace.set_span_in_context(root)
        cursor = start_ns  # node timings are laid end to end; they show where the time went, not exact wall-clock offsets
        for node, ms in (e.node_timings or {}).items():
            dur = int(ms * 1e6)
            child = self._tracer.start_span(f"gateway.{node}", context=ctx, start_time=cursor)
            child.end(end_time=cursor + dur)
            cursor += dur
        if e.status != "ok":
            root.set_status(trace.Status(trace.StatusCode.ERROR, e.error_class or "error"))
        root.end(end_time=end_ns)

        m = {"status": e.status, "model": e.model or "", "provider": e.provider or "", "task_type": e.task_type or "", "origin": e.origin}
        self._requests.add(1, m)
        if e.latency_ms is not None:
            self._duration.record(e.latency_ms, {k: m[k] for k in ("status", "model", "provider")})
        if e.fell_back:
            self._fallbacks.add(1, {"model": m["model"], "provider": m["provider"]})
        for kind, n in (("input", e.prompt_tokens), ("output", e.completion_tokens)):
            if n:
                self._tokens.add(n, {"model": m["model"], "kind": kind})
        if e.cost_usd:
            self._cost.add(e.cost_usd, {"model": m["model"], "provider": m["provider"]})

    def flush(self) -> None:
        for p in (self._tp, self._mp):
            try:
                p.force_flush(timeout_millis=3000)
            except Exception:
                log.debug("telemetry flush failed", exc_info=True)

    def shutdown(self) -> None:
        for p in (self._tp, self._mp):
            try:
                p.shutdown()
            except Exception:
                log.debug("telemetry shutdown failed", exc_info=True)


def _sentry_trace_id() -> str | None:
    try:
        import sentry_sdk

        if not sentry_sdk.is_initialized():
            return None
        ctx = sentry_sdk.get_current_scope().get_trace_context()
        return str(ctx.get("trace_id")) if ctx and ctx.get("trace_id") else None
    except Exception:
        return None


def init_telemetry(settings: Settings, *, inflight: Callable[[], int], open_circuits: Callable[[], int], flags_on: Callable[[], int],
                   jobs_queued: Callable[[], int] = lambda: 0, span_exporter: Any = None, metric_reader: Any = None) -> Telemetry | None:
    """Start exporting when an OTLP endpoint is set (or exporters are injected, which tests do). None means off."""
    if not (settings.otel_endpoint or span_exporter is not None):
        return None
    try:
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor
        from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
    except ImportError:
        log.warning("GATEWAY_OTEL_ENDPOINT is set but the OpenTelemetry SDK is not installed (uv sync --extra otel); telemetry is off")
        return None
    resource = Resource.create({
        "service.name": SERVICE, "deployment.environment": settings.environment,
        "service.version": os.environ.get("RENDER_GIT_COMMIT") or os.environ.get("VERCEL_GIT_COMMIT_SHA") or "unknown",
    })
    tp = TracerProvider(resource=resource, sampler=ParentBased(TraceIdRatioBased(settings.otel_traces_sample_ratio)))
    if span_exporter is not None:
        tp.add_span_processor(SimpleSpanProcessor(span_exporter))
        readers = [metric_reader] if metric_reader is not None else []
    else:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader

        base = (settings.otel_endpoint or "").rstrip("/")
        tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{base}/v1/traces")))
        readers = [PeriodicExportingMetricReader(OTLPMetricExporter(endpoint=f"{base}/v1/metrics"),
                                                 export_interval_millis=int(settings.otel_metrics_interval_s * 1000))]
    mp = MeterProvider(resource=resource, metric_readers=readers)
    log.info("OpenTelemetry export is on")
    return Telemetry(tp, mp, inflight=inflight, open_circuits=open_circuits, flags_on=flags_on, jobs_queued=jobs_queued)


async def watch_control_plane(cp: Any, telemetry: Telemetry, interval_s: float = 30.0) -> None:
    """Keep the control-plane-lag gauge current: seconds since its last completed run (None until one has completed)."""
    import asyncio
    from datetime import UTC, datetime

    while True:
        try:
            last = (await cp.status()).get("last_success_at")
            telemetry.cp_lag_s = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds() if last else None
        except asyncio.CancelledError:
            raise
        except Exception:
            log.debug("could not read the control plane status for telemetry", exc_info=True)
        await asyncio.sleep(interval_s)
