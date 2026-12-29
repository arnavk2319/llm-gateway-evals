# Observability

Two independent channels. Both are off until configured, and neither ever carries a prompt or a reply.

| | Sentry | OpenTelemetry (OTLP/HTTP) |
|---|---|---|
| For | errors and alerts | request traces and metrics |
| Switch | `SENTRY_DSN` | `GATEWAY_OTEL_ENDPOINT` |
| Install | always present | `uv sync --extra otel` (Render build: `uv sync --frozen --no-dev --extra otel`) |

## Turn on OpenTelemetry

1. Run a collector, or use a hosted OTLP endpoint (Grafana Cloud, Honeycomb, Datadog and others accept OTLP/HTTP).
2. Set on the gateway: `GATEWAY_OTEL_ENDPOINT=https://<collector>:4318` (the gateway adds `/v1/traces` and `/v1/metrics`).
3. Credentials go in the standard variable, for example `OTEL_EXPORTER_OTLP_HEADERS=authorization=Bearer <token>`.
4. Optional: `GATEWAY_OTEL_TRACES_SAMPLE_RATIO` (default 1.0), `GATEWAY_OTEL_METRICS_INTERVAL_S` (default 30).

If the endpoint is set but the extra is not installed, the gateway logs one warning and keeps running without telemetry.

Minimal local collector (`otel-collector.yaml`), printing what it receives:

```yaml
receivers:
  otlp:
    protocols:
      http: { endpoint: 0.0.0.0:4318 }
exporters:
  debug: { verbosity: detailed }
service:
  pipelines:
    traces:  { receivers: [otlp], exporters: [debug] }
    metrics: { receivers: [otlp], exporters: [debug] }
```

```bash
docker run --rm -p 4318:4318 -v $PWD/otel-collector.yaml:/etc/otelcol/config.yaml otel/opentelemetry-collector:latest
```

## What is exported

**Traces.** One trace per request: `gateway.request` with one child per graph node (`gateway.intake`, `gateway.route`,
`gateway.call`, ...). Attributes: `gateway.run_id`, `gateway.span_id` (the id in the dashboard and in `x-gateway-call-id`),
`gateway.policy_version`, `gateway.task_type`, `gateway.origin`, `gateway.attempts`, `gateway.fell_back`, `gen_ai.system`,
`gen_ai.response.model`, token counts, `error.type`, and `sentry.trace_id` when Sentry is on. Search a backend by
`gateway.run_id` to see every request of one agent run. Node spans are laid end to end from the recorded node timings, so
they show where the time went, not exact wall-clock offsets. Requests rejected before profiling (bad credential,
validation) are not traced, as they have no span in the store either.

**Metrics.**

| Name | Type | Attributes |
|---|---|---|
| `gateway.requests` | counter | status, model, provider, task_type, origin |
| `gateway.request.duration` (ms) | histogram | status, model, provider |
| `gateway.fallbacks` | counter | model, provider |
| `gateway.tokens` | counter | model, kind (input/output) |
| `gateway.cost` (USD, list price) | counter | model, provider |
| `gateway.inflight` | gauge | requests in flight on this instance (the gateway has no queue; this is the depth that matters) |
| `gateway.circuits.open` | gauge | provider and model circuits not closed |
| `gateway.flags.active` | gauge | kill switches that are on |
| `gateway.jobs.queued` | gauge | async jobs waiting for a worker (the queue depth; 0 when jobs are off) |
| `gateway.control_plane.lag` (s) | gauge | seconds since the control plane last completed a run (absent until one has) |

Suggested alerts: `gateway.control_plane.lag` above `GATEWAY_CP_STALE_AFTER_H`; `gateway.circuits.open` above 0 for 10
minutes; `gateway.fallbacks` over `gateway.requests` above 10%; `gateway.flags.active` above 0 (someone switched something off).

Per-instance gauges (`inflight`, `circuits.open`) are one value per instance; add the instances' values for a total.
