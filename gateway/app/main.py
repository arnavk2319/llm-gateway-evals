from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import json
import logging
import math
import random
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.middleware.cors import CORSMiddleware

from . import capture, observability
from .audit import AuditMiddleware
from .auth import KEY_PREFIX, Authenticator, AuthError, Principal, hash_key
from .config import ENV_FILES, Settings
from .control_plane.api import build_router as build_control_plane_router
from .control_plane.evaluation import make_eval_nodes
from .control_plane.graph import CPContext
from .control_plane.internal import InternalClient
from .control_plane.loop import PolicyLoop, make_loop_nodes
from .control_plane.runtime import ControlPlane
from .control_plane.store import ControlPlaneStore
from .dashboard_api import build_router as build_dashboard_router
from .events import build_log_events, build_span_event
from .flags import FlagStore
from .graph.build import build_graph
from .graph.nodes import Deps
from .idempotency import IdempotencyCache, namespace
from .jobs import JobStore, JobWorker
from .jobs import build_router as build_jobs_router
from .lineage import Lineage
from .load import LoadTracker, RetryBudget
from .policy import PolicyStore
from .probes import run_probes
from .provider_usage import run_refresh
from .providers.health import ProviderHealth
from .providers.registry import ProviderRegistry
from .schemas import ChatRequest
from .sinks import EventSink, MemorySink, make_sink
from .stream_guard import guard_for
from .telemetry import Telemetry, init_telemetry, watch_control_plane

log = logging.getLogger("gateway")

for _f in ENV_FILES:  # export provider keys (GROQ_API_KEY, ...) to os.environ
    load_dotenv(_f)


@dataclass
class Runtime:
    settings: Settings
    sink: EventSink
    policy_store: PolicyStore
    graph: Any
    deps: Deps
    idem: IdempotencyCache = field(default_factory=lambda: IdempotencyCache(300.0, 1000))
    tasks: set[asyncio.Task] = field(default_factory=set)
    control_plane: ControlPlane | None = None
    telemetry: Telemetry | None = None
    jobs: JobWorker | None = None


def _usage_from_body(body: dict[str, Any] | None) -> tuple[dict[str, int], int]:
    body = body or {}
    u = body.get("usage") or {}
    details = u.get("prompt_tokens_details") or {}
    usage = {
        "prompt_tokens": int(u.get("prompt_tokens") or 0),
        "completion_tokens": int(u.get("completion_tokens") or 0),
        "cached_tokens": int(details.get("cached_tokens") or 0),
    }
    chars = 0
    try:
        content = body["choices"][0]["message"].get("content")
        chars = len(content) if isinstance(content, str) else 0
    except (KeyError, IndexError, TypeError):
        pass
    return usage, chars


def _is_dashboard(request: Request, settings: Settings) -> bool:
    token = (settings.dashboard_token or "").encode()
    header = request.headers.get("authorization", "")
    supplied = header[7:].strip().encode() if header[:7].lower() == "bearer " else b""
    return bool(token) and bool(supplied) and hmac.compare_digest(supplied, token)


def client_ip(request: Request, trusted_hops: int) -> str | None:
    """The caller's address: the Nth from the right of X-Forwarded-For when `trusted_hops` proxies sit in front (the
    entries to the left are whatever the caller sent), else the socket address."""
    if trusted_hops > 0:
        parts = [p.strip() for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        if len(parts) >= trusted_hops:
            return parts[-trusted_hops]
    return request.client.host if request.client else None


async def _emit(
    rt: Runtime,
    state: dict[str, Any],
    *,
    graph_ms: float,
    usage: dict[str, int] | None = None,
    completion_chars: int = 0,
    status: str | None = None,
    error_class: str | None = None,
    latency_ms: float | None = None,
) -> None:
    """Write spans and tagged log events to the event store. Never raises."""
    if latency_ms is None:
        latency_ms = (time.monotonic() - state.get("started", time.monotonic())) * 1000
    try:  # tokens a provider just spent count against its tokens-per-minute budget
        route = state.get("selected_route")
        if usage and route is not None:
            rt.deps.load.note_tokens(route.primary.provider, int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0)))
    except Exception:
        log.debug("token accounting failed", exc_info=True)
    # Requests rejected before profiling (bad credential, validation) are log events only:
    # anyone can send those, so they must not create spans or runs.
    rejected = bool(state.get("error")) and not state.get("task_profile")

    logs = []
    try:
        logs = build_log_events(state)
        observability.report_logs(logs)  # alert-worthy ones go to Sentry; tags get the event id
        if rt.settings.emit_events_inline:
            observability.flush()
    except Exception as e:
        log.exception("failed to build log events")
        observability.capture("log event build failed", tags={"where": "emit"}, exc=e)

    try:
        if not rejected:
            span = build_span_event(
                state, latency_ms=latency_ms, graph_ms=graph_ms, usage=usage,
                completion_chars=completion_chars, status=status, error_class=error_class,
            )
            if rt.telemetry is not None:
                rt.telemetry.record(span)
            if span.status == "ok" and capture.eligible(rt.settings, state):
                span.content = capture.build_content(rt.settings, state)
            events = [span, *state.get("internal_spans", [])]
            await rt.sink.write_many(events)
    except Exception as e:
        log.exception("failed to write spans")
        observability.capture("span write failed", tags={"where": "emit"}, exc=e)

    try:
        await rt.sink.write_logs(logs)
    except Exception as e:
        log.exception("failed to write log events")
        observability.capture("log write failed", tags={"where": "emit"}, exc=e)


class BodyLimitMiddleware:
    """Reject oversized request bodies before they are parsed (declared or streamed)."""

    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        declared = dict(scope["headers"]).get(b"content-length")
        if declared and declared.isdigit() and int(declared) > self.max_bytes:
            return await self._reject(scope, receive, send)

        seen = 0
        exceeded = False
        started = False

        async def limited_receive():
            nonlocal seen, exceeded
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > self.max_bytes:
                    exceeded = True
                    raise _TooLarge
            return msg

        async def guarded_send(msg):
            nonlocal started
            if exceeded:  # the app may have turned the cut-off into its own 400: replace it
                return
            if msg["type"] == "http.response.start":
                started = True
            await send(msg)

        try:
            await self.app(scope, limited_receive, guarded_send)
        except _TooLarge:
            pass
        if exceeded and not started:
            await self._reject(scope, receive, send)

    async def _reject(self, scope, receive, send):
        resp = JSONResponse(
            {"error": {"message": f"request body exceeds {self.max_bytes} bytes",
                       "type": "invalid_request_error", "code": "request_too_large"}},
            status_code=413,
        )
        await resp(scope, receive, send)


class _TooLarge(Exception):
    pass


def create_app(
    settings: Settings | None = None,
    sink: EventSink | None = None,
    sentry_overrides: dict[str, Any] | None = None,
    span_exporter: Any = None,  # tests inject an in-memory exporter; production uses GATEWAY_OTEL_ENDPOINT
    metric_reader: Any = None,
) -> FastAPI:
    settings = settings or Settings()
    observability.init_sentry(settings, **(sentry_overrides or {}))

    async def run_job(job: dict[str, Any]) -> tuple[str, Any]:
        """Run one async job through the same graph as a request, as the identity that submitted it (ticket #80)."""
        rt: Runtime = app.state.rt
        p = job["principal"]
        if p.get("key_hash") and not await rt.deps.auth.key_still_valid(p["key_hash"]):
            return "error", {"status": 401, "body": {"error": {
                "message": "the credential that submitted this job is no longer valid", "type": "invalid_request_error", "code": "credential_revoked"}}}
        principal = Principal(
            name=p["name"], key_id=p["key_id"], auth_method=p["auth_method"], allowed_models=p["allowed_models"],
            rate_limit_per_min=p["rate_limit_per_min"], user_id=p["user_id"], eval_sampling=p["eval_sampling"])
        headers = {"x-run-id": job["id"], **job["headers"], "x-gateway-client-ip": ""}
        state: dict[str, Any] = {"request": ChatRequest.model_validate(job["request"]), "headers": headers, "origin": "external",
                                 "timings": {}, "principal": principal}
        if not rt.deps.load.enter():
            return "busy", None
        t0 = time.perf_counter()
        try:
            final_state = await rt.graph.ainvoke(state, config={"recursion_limit": 60})
        finally:
            rt.deps.load.leave()
        graph_ms = (time.perf_counter() - t0) * 1000
        final = final_state["final"]
        if final["kind"] == "json":
            usage, chars = _usage_from_body(final["body"])
            await _emit(rt, final_state, graph_ms=graph_ms, usage=usage, completion_chars=chars)
            return "ok", final["body"]
        if final["kind"] == "error":
            await _emit(rt, final_state, graph_ms=graph_ms)
            return "error", {"status": final["status"], "body": final["body"]}
        await final["handle"].aclose()  # a stream cannot be a job (submit refuses it); never leave one open
        return "error", {"status": 500, "body": {"error": {"message": "a job produced a stream", "type": "server_error", "code": "internal_error"}}}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        client = httpx.AsyncClient(limits=httpx.Limits(max_connections=100, max_keepalive_connections=20))
        sink_ = sink or await make_sink(settings)
        policy_store = PolicyStore(settings.policy_path, settings.policy_ttl_s, sink_)
        await policy_store.startup()
        pool = getattr(sink_, "pool", None)
        cp_store = ControlPlaneStore(pool) if pool is not None else None
        flags = FlagStore(cp_store, settings.flags_ttl_s)  # kill switches live next to the control plane's state
        deps = Deps(
            settings=settings,
            policy_store=policy_store,
            registry=ProviderRegistry(client, settings),
            lineage=Lineage(sink_),
            auth=Authenticator(settings, sink_),
            health=ProviderHealth(),
            load=LoadTracker(settings.max_inflight),
            retry_budget=RetryBudget(),
            rng=random.Random(settings.balance_seed) if settings.balance_seed is not None else None,  # noqa: S311
            flags=flags,
        )
        app.state.rt = Runtime(
            settings=settings, sink=sink_, policy_store=policy_store, graph=build_graph(deps), deps=deps,
            idem=IdempotencyCache(settings.idempotency_ttl_s, settings.idempotency_max_entries),
        )
        if settings.control_plane_enabled and cp_store is not None:
            ctx = CPContext(
                store=cp_store, max_spans=settings.cp_max_spans, settle_s=settings.cp_settle_s,
                budget_s=settings.cp_tick_budget_s, stale_after_h=settings.cp_stale_after_h, retention_days=settings.retention_days,
                extras={"settings": settings, "policy_store": policy_store, "sink": sink_, "client": InternalClient(deps.registry, sink_),
                        "golden_calls_per_tick": settings.cp_golden_calls_per_tick, "flags": flags},
            )
            ctx.extras["loop"] = PolicyLoop(ctx.store, sink_, policy_store, client=ctx.extras["client"])
            app.state.rt.control_plane = ControlPlane(ctx, [*make_eval_nodes(ctx), *make_loop_nodes(ctx)])
        jobs_task = None
        if settings.jobs_enabled and pool is not None:
            app.state.rt.jobs = JobWorker(JobStore(pool), run_job, settings)
            jobs_task = asyncio.create_task(app.state.rt.jobs.run_forever())
        telemetry = init_telemetry(
            settings, inflight=lambda: int(deps.load.snapshot()["global_inflight"]),
            open_circuits=lambda: sum(1 for group in deps.health.snapshot().values() for c in group.values() if c["state"] != "closed"),
            flags_on=lambda: sum(map(len, (flags.cached.disabled_providers, flags.cached.disabled_models)))
            + int(flags.cached.canary_off) + int(flags.cached.control_plane_paused),
            jobs_queued=lambda: app.state.rt.jobs.queued if app.state.rt.jobs is not None else 0,
            span_exporter=span_exporter, metric_reader=metric_reader,
        )
        app.state.rt.telemetry = telemetry
        probe_task = asyncio.create_task(run_probes(deps)) if settings.health_probes != "off" else None
        usage_task = asyncio.create_task(run_refresh(deps, sink_))
        lag_task = (asyncio.create_task(watch_control_plane(app.state.rt.control_plane, telemetry))
                    if telemetry is not None and app.state.rt.control_plane is not None else None)
        yield
        if app.state.rt.jobs is not None:
            await app.state.rt.jobs.stop()  # running jobs go back in the queue
        for t in (probe_task, usage_task, lag_task, jobs_task):
            if t is not None:
                t.cancel()
        await asyncio.gather(*(t for t in (probe_task, usage_task, lag_task, jobs_task) if t is not None), return_exceptions=True)
        if telemetry is not None:
            telemetry.shutdown()
        await client.aclose()
        await sink_.close()

    app = FastAPI(
        title="LLM Gateway", version="0.1.0", lifespan=lifespan,
        docs_url="/docs" if settings.docs_on else None,
        redoc_url="/redoc" if settings.docs_on else None,
        openapi_url="/openapi.json" if settings.docs_on else None,
    )
    @app.exception_handler(RequestValidationError)
    async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Same 422 body as FastAPI's default, but any non-finite float in the reported input (e.g. a client that
        # sent 1e309, which parses to inf) is rendered as text first. Starlette serializes with allow_nan=False,
        # so an un-sanitized inf/nan would raise during render and the client would get a 500 instead of a 422.
        def finite(obj: Any) -> Any:
            if isinstance(obj, float):
                return obj if math.isfinite(obj) else repr(obj)
            if isinstance(obj, dict):
                return {k: finite(v) for k, v in obj.items()}
            if isinstance(obj, (list, tuple)):
                return [finite(v) for v in obj]
            return obj

        return JSONResponse(status_code=422, content={"detail": finite(jsonable_encoder(exc.errors()))})

    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_request_bytes)
    if settings.cors_origin_list:  # off by default: the gateway is for servers; a browser app needs its origin listed
        app.add_middleware(
            CORSMiddleware, allow_origins=settings.cors_origin_list, allow_credentials=False, allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["authorization", "content-type", "idempotency-key"], max_age=600)
    if settings.dashboard_api_enabled:  # off unless a 32+ character token is configured (ADR 0001)
        app.include_router(build_dashboard_router(settings))
        app.add_middleware(AuditMiddleware)

    if settings.control_plane_enabled:  # off unless a 32+ character token is configured (ADR 0002)
        app.include_router(build_control_plane_router(settings))

    if settings.jobs_enabled:  # optional async jobs (ticket #80); they also need Postgres at run time
        async def authenticate_request(request: Request) -> Principal:
            rt: Runtime = request.app.state.rt
            return await rt.deps.auth.authenticate(request.headers.get("authorization"), client_ip(request, settings.trusted_proxy_hops))

        def key_hash_of(request: Request) -> str | None:
            token = (request.headers.get("authorization") or "")[7:].strip()
            return hash_key(token) if token.startswith(KEY_PREFIX) else None

        app.include_router(build_jobs_router(settings, authenticate_request, key_hash_of))

    @app.get("/healthz")
    async def healthz(request: Request):
        rt: Runtime = request.app.state.rt
        policy = await rt.policy_store.get()
        # A public probe answers only "up". What the gateway is made of (sink, policy version, which providers are
        # failing) is for the dashboard's token, or for local development.
        if not (settings.debug_enabled or _is_dashboard(request, settings)):
            return {"ok": True}
        return {"ok": True, "sink": type(rt.sink).__name__, "policy_version": policy.version, "circuits": rt.deps.health.snapshot()}

    @app.get("/v1/models")
    async def models(request: Request):
        rt: Runtime = request.app.state.rt
        try:  # which models exist is for credentialed callers, as with OpenAI
            principal = await rt.deps.auth.authenticate(request.headers.get("authorization"), client_ip(request, settings.trusted_proxy_hops))
        except AuthError as e:
            return JSONResponse({"error": {"message": e.description, "type": e.error, "code": e.error}}, status_code=e.status, headers=e.headers)
        policy = await rt.policy_store.get()
        visible = [m for m in policy.available_models() if not principal.allowed_models or m.id in principal.allowed_models]
        data = [{"id": "auto", "object": "model", "owned_by": "gateway"}] + [
            {"id": m.id, "object": "model", "owned_by": m.provider, "tier": m.tier, "family": m.family}
            for m in visible
        ]
        return {"object": "list", "data": data}

    if settings.debug_enabled:

        @app.get("/internal/policy")
        async def active_policy(request: Request):
            rt: Runtime = request.app.state.rt
            return (await rt.policy_store.get()).model_dump(mode="json")

        @app.get("/internal/load")
        async def load_view(request: Request):
            rt: Runtime = request.app.state.rt
            return {**rt.deps.load.snapshot(), "retry_budget": {"tokens": round(rt.deps.retry_budget.tokens, 2),
                                                                "denied": rt.deps.retry_budget.denied}}

        @app.get("/internal/events")
        async def recent_events(request: Request, limit: int = 50):
            rt: Runtime = request.app.state.rt
            if not isinstance(rt.sink, MemorySink):
                return JSONResponse({"error": "only available with the in-memory sink"}, status_code=404)
            return [e.to_dict() for e in list(rt.sink.events)[-limit:]]

    @app.post("/v1/chat/completions")
    async def chat_completions(req: ChatRequest, request: Request):
        rt: Runtime = request.app.state.rt
        headers = {k.lower(): v for k, v in request.headers.items()}
        headers["x-gateway-client-ip"] = client_ip(request, settings.trusted_proxy_hops) or ""  # never the caller's own header

        idem = headers.get("idempotency-key")
        idem_ns = namespace(headers.get("authorization"))
        if idem and not req.stream:
            hit = rt.idem.get(idem_ns, idem)
            if hit is not None:
                # A replay skips the graph, so check the credential here: a key revoked since the original call, or
                # one over its limits, must not be served from the cache.
                try:
                    await rt.deps.auth.authenticate(headers.get("authorization"), headers.get("x-gateway-client-ip") or None)
                except AuthError:
                    hit = None
            if hit is not None:
                return JSONResponse(hit[0], headers={**hit[1], "x-gateway-idempotent-replay": "true"})

        # The whole process has a limit on requests it will work on at once. Past it a request is refused at once,
        # with a hint when to retry, instead of queueing until everything is slow. A stream holds its place until
        # it ends.
        if not rt.deps.load.enter():
            return JSONResponse(
                {"error": {"message": "The gateway is at capacity. Retry shortly.", "type": "overloaded",
                           "code": "overloaded"}},
                status_code=503, headers={"Retry-After": "1"},
            )
        held = True

        def release() -> None:
            nonlocal held
            if held:
                held = False
                rt.deps.load.leave()

        state: dict[str, Any] = {"request": req, "headers": headers, "origin": "external", "timings": {}}
        t0 = time.perf_counter()
        try:
            final_state = await rt.graph.ainvoke(state, config={"recursion_limit": 60})
        except BaseException:
            release()
            raise
        graph_ms = (time.perf_counter() - t0) * 1000
        final = final_state["final"]
        hdr = final["headers"]

        if final["kind"] != "stream":
            release()  # the response is built; writing it out does not count against the limit

        if final["kind"] == "json":
            usage, chars = _usage_from_body(final["body"])
            if idem:
                rt.idem.put(idem_ns, idem, final["body"], hdr)
            emit = functools.partial(_emit, rt, final_state, graph_ms=graph_ms, usage=usage,
                                     completion_chars=chars)
            if settings.emit_events_inline:
                await emit()
                return JSONResponse(final["body"], status_code=200, headers=hdr)
            return JSONResponse(final["body"], status_code=200, headers=hdr, background=BackgroundTask(emit))

        if final["kind"] == "error":
            emit = functools.partial(_emit, rt, final_state, graph_ms=graph_ms)
            if settings.emit_events_inline:
                await emit()
                return JSONResponse(final["body"], status_code=final["status"], headers=hdr)
            return JSONResponse(final["body"], status_code=final["status"], headers=hdr,
                                background=BackgroundTask(emit))

        handle = final["handle"]
        outcome = {"status": "ok", "error_class": None}

        async def finalize() -> None:
            try:
                await handle.aclose()
            except Exception:
                log.exception("closing provider stream failed")
            finally:
                release()
            if guard is not None:
                if guard.notes:
                    final_state["safety_notes"] = [*final_state.get("safety_notes", []), *guard.notes]
                if guard.abort_class and outcome["status"] == "ok":
                    outcome.update(status="stream_error", error_class=guard.abort_class)
            await _emit(
                rt, final_state, graph_ms=graph_ms, usage=handle.usage,
                completion_chars=handle.completion_chars,
                status=outcome["status"], error_class=outcome["error_class"],
            )

        guard = guard_for(final_state["policy"].safety, final_state["request"])

        async def upstream():
            yield handle.first
            async for chunk in handle.iterator:
                handle.observe(chunk)
                yield chunk

        async def body_iter():
            try:
                async for chunk in (guard.wrap(upstream()) if guard else upstream()):
                    yield chunk
            except asyncio.CancelledError:
                outcome.update(status="stream_error", error_class="client_disconnect")
                raise
            except Exception as e:
                outcome.update(status="stream_error", error_class="stream_error")
                err = {"error": {"message": f"upstream stream failed: {type(e).__name__}",
                                 "type": "stream_error"}}
                yield f"data: {json.dumps(err)}\n\n"
            finally:
                # Detached so client disconnects (task cancellation) can't skip it.
                task = asyncio.create_task(finalize())
                rt.tasks.add(task)
                task.add_done_callback(rt.tasks.discard)
                if settings.emit_events_inline:  # keep the invocation alive until events are written
                    with contextlib.suppress(asyncio.CancelledError):
                        await asyncio.wait({task}, timeout=10)

        return StreamingResponse(body_iter(), media_type="text/event-stream", headers=hdr)

    return app


app = create_app()
