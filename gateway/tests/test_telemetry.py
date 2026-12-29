"""OpenTelemetry export (ticket #79): spans carry the gateway's ids and no prompt text, metrics count what happened."""

from __future__ import annotations

import httpx
import pytest
from conftest import chat

from app.config import Settings
from app.main import create_app
from app.sinks import MemorySink

pytest.importorskip("opentelemetry.sdk")
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter  # noqa: E402


async def run(requests, **overrides):
    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    cfg = dict(mock_latency_scale=0.0, sink="memory", database_url=None, api_keys="", dashboard_token=None, balance_seed=0)
    cfg.update(overrides)
    app = create_app(Settings(**cfg), sink=MemorySink(), span_exporter=exporter, metric_reader=reader)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            c.app = app  # type: ignore[attr-defined]
            results = [await c.post("/v1/chat/completions", **kw) for kw in requests]
        metrics = reader.get_metrics_data()
    return results, exporter.get_finished_spans(), metrics, app


def metric(metrics, name):
    for rm in metrics.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                if m.name == name:
                    return m
    return None


async def test_a_request_becomes_a_trace_with_the_gateways_ids():
    (r,), spans, _, _ = await run([{"json": chat("hello there"), "headers": {"x-run-id": "run_otel_1"}}])
    assert r.status_code == 200
    root = next(s for s in spans if s.name == "gateway.request")
    assert root.attributes["gateway.run_id"] == "run_otel_1"
    assert root.attributes["gateway.span_id"] == r.headers["x-gateway-call-id"]
    assert root.attributes["gen_ai.response.model"] == "mock/small" and root.attributes["gateway.policy_version"] == 1
    children = {s.name for s in spans if s.parent is not None and s.parent.span_id == root.context.span_id}
    assert {"gateway.intake", "gateway.route", "gateway.call", "gateway.respond"} <= children
    assert len({s.context.trace_id for s in spans}) == 1  # one trace per request


async def test_no_prompt_or_reply_text_is_exported():
    secret = "my-very-private-prompt-text"
    _, spans, _, _ = await run([{"json": chat(secret)}])
    blob = " ".join(str(dict(s.attributes or {})) + s.name for s in spans)
    assert secret not in blob and "[mock/small]" not in blob


async def test_a_request_rejected_before_profiling_exports_nothing():
    (r,), spans, _, _ = await run([{"json": {"model": "mock/small", "messages": []}}])
    assert r.status_code == 400
    assert not [s for s in spans if s.name == "gateway.request"]  # no span in the store either


async def test_a_fallback_is_counted_and_a_failure_is_an_error_span():
    # mock/small fails once, the request falls back to another model and succeeds
    (r,), spans, metrics, _ = await run([{"json": chat("hello there"), "headers": {"x-mock-behavior": "mock/small=error_500"}}])
    assert r.status_code == 200
    root = next(s for s in spans if s.name == "gateway.request")
    assert root.attributes["gateway.fell_back"] is True and root.attributes["gateway.attempts"] >= 2
    assert sum(p.value for p in metric(metrics, "gateway.fallbacks").data.data_points) == 1
    # every model fails: the request is an error span with the error class
    (r2,), spans2, _, _ = await run([{"json": chat("hello there"), "headers": {"x-mock-behavior": "*=error_500"}}])
    assert r2.status_code >= 500
    bad = next(s for s in spans2 if s.name == "gateway.request")
    assert bad.status.status_code.name == "ERROR" and bad.attributes["error.type"]


async def test_metrics_count_requests_and_time():
    _, _, metrics, _ = await run([{"json": chat("hello")}, {"json": chat("hello again")}])
    total = sum(p.value for p in metric(metrics, "gateway.requests").data.data_points)
    assert total == 2
    assert sum(p.count for p in metric(metrics, "gateway.request.duration").data.data_points) == 2
    assert metric(metrics, "gateway.tokens") is not None
    assert metric(metrics, "gateway.inflight").data.data_points[0].value == 0


async def test_flag_and_circuit_gauges_follow_the_gateway():
    exporter, reader = InMemorySpanExporter(), InMemoryMetricReader()
    app = create_app(Settings(mock_latency_scale=0.0, sink="memory", database_url=None, api_keys="", dashboard_token=None),
                     sink=MemorySink(), span_exporter=exporter, metric_reader=reader)
    async with app.router.lifespan_context(app):
        await app.state.rt.deps.flags.update({"disabled_models": ["mock/small"], "canary_off": True}, "a", "2026-12-29T00:00:00+00:00")
        assert metric(reader.get_metrics_data(), "gateway.flags.active").data.data_points[0].value == 2


async def test_it_is_off_without_an_endpoint():
    app = create_app(Settings(mock_latency_scale=0.0, sink="memory", database_url=None, api_keys="", dashboard_token=None), sink=MemorySink())
    async with app.router.lifespan_context(app):
        assert app.state.rt.telemetry is None


def test_a_missing_sdk_leaves_it_off(monkeypatch):
    import builtins

    from app.telemetry import init_telemetry

    real = builtins.__import__

    def fake(name, *a, **k):
        if name.startswith("opentelemetry.sdk"):
            raise ImportError(name)
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake)
    assert init_telemetry(Settings(otel_endpoint="http://collector:4318"), inflight=lambda: 0, open_circuits=lambda: 0, flags_on=lambda: 0) is None


async def test_the_real_otlp_exporter_posts_traces_and_metrics_to_the_endpoint():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("content-length", 0)))
            seen.append(self.path)
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        app = create_app(Settings(mock_latency_scale=0.0, sink="memory", database_url=None, api_keys="", dashboard_token=None,
                                  otel_endpoint=f"http://127.0.0.1:{server.server_port}"), sink=MemorySink())
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
                assert (await c.post("/v1/chat/completions", json=chat("hello"))).status_code == 200
        # leaving the lifespan shut the providers down, which flushes both pipelines
    finally:
        server.shutdown()
    assert "/v1/traces" in seen and "/v1/metrics" in seen
