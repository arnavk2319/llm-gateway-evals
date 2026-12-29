"""Optional async jobs (ticket #80): POST /v1/jobs accepts a chat request now, a background worker runs it, GET /v1/jobs/{id}
returns the result. For calls that are long, or too many to hold a connection open for.

How it stays safe and bounded
- Off unless GATEWAY_JOBS_ENABLED=1, and it needs Postgres and a long-running instance (a worker loop runs in the process).
- The caller is authenticated once, at submit (rate limits and quotas count there). The job then runs as that identity, with
  no credential stored: the job keeps the key's hash, and the worker re-checks the key is still valid before it runs.
- Each owner may have `jobs_max_active_per_user` jobs queued or running; the whole queue is capped. Both refuse, they do not queue.
- A job is claimed with a lease. A worker that dies leaves the lease to lapse and the job goes back in the queue (up to
  `jobs_max_attempts` attempts in all), so jobs resume after a restart. A job that exceeds its deadline fails, it is not retried.
- A job and its result are deleted at expiry (`jobs_ttl_h`) and with the owner's account. The prompt and reply sit in the row
  until then, which is why jobs are opt-in.
- The run is an ordinary request: it goes through the same graph, is routed and measured like any other, and its run id is the job id.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from .auth import AuthError
from .config import Settings
from .schemas import ChatRequest

log = logging.getLogger("gateway.jobs")

PASS_HEADERS = ("x-run-id", "x-node-role", "x-task-type", "x-quality-hint", "x-parent-call-id", "x-gateway-allow-fallback")
ACTIVE = ("queued", "running")


def new_job_id() -> str:
    return "job_" + secrets.token_hex(10)


def owner_of(principal: Any) -> str:
    return principal.user_id or (f"key:{principal.key_id}" if principal.key_id else f"name:{principal.name}")


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat() if t else None


def public_view(row: dict[str, Any]) -> dict[str, Any]:
    out = {
        "id": row["id"], "object": "job", "status": row["status"], "attempts": row["attempts"],
        "created_at": _iso(row["created_at"]), "started_at": _iso(row["started_at"]),
        "finished_at": _iso(row["finished_at"]), "expires_at": _iso(row["expires_at"]),
    }
    if row["status"] == "succeeded":
        out["result"] = row["result"]
    if row["status"] == "failed":
        out["error"] = row["error"]
    return out


class JobStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def _all(self, query: str, params: Any = ()) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return await cur.fetchall() if cur.description else []

    async def submit(
        self, *, job_id: str, owner: str, request: dict[str, Any], headers: dict[str, str], principal: dict[str, Any],
        idem: str | None, ttl_h: float, max_active: int, max_queued: int,
    ) -> tuple[str, dict[str, Any] | None]:
        """("created" | "replay" | "owner_limit" | "queue_full", the job row for the first two)."""
        async with self._pool.connection() as conn, conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [owner])  # one submit per owner at a time
            if idem:
                await cur.execute("SELECT id, owner, status, request, headers, principal, result, error, attempts, created_at, started_at, finished_at, expires_at FROM jobs WHERE owner = %s AND idempotency_key = %s", [owner, idem])
                if (row := await cur.fetchone()) is not None:
                    return "replay", row
            await cur.execute("SELECT count(*) FILTER (WHERE owner = %s) AS mine, count(*) AS total FROM jobs WHERE status IN ('queued','running')", [owner])
            counts = await cur.fetchone() or {"mine": 0, "total": 0}
            if counts["mine"] >= max_active:
                return "owner_limit", None
            if counts["total"] >= max_queued:
                return "queue_full", None
            await cur.execute(
                """INSERT INTO jobs (id, owner, request, headers, principal, idempotency_key, expires_at)
                    VALUES (%s, %s, %s, %s, %s, %s, now() + %s * interval '1 hour') RETURNING id, owner, status, request, headers, principal, result, error, attempts, created_at, started_at, finished_at, expires_at""",
                [job_id, owner, Jsonb(request), Jsonb(headers), Jsonb(principal), idem, ttl_h])
            return "created", await cur.fetchone()

    async def get(self, owner: str, job_id: str) -> dict[str, Any] | None:
        rows = await self._all("SELECT id, owner, status, request, headers, principal, result, error, attempts, created_at, started_at, finished_at, expires_at FROM jobs WHERE id = %s AND owner = %s AND expires_at > now()", [job_id, owner])
        return rows[0] if rows else None

    async def list(self, owner: str, limit: int = 20) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT id, owner, status, request, headers, principal, result, error, attempts, created_at, started_at, finished_at, expires_at FROM jobs WHERE owner = %s AND expires_at > now() ORDER BY created_at DESC LIMIT %s", [owner, limit])

    async def cancel(self, owner: str, job_id: str) -> str:
        """"canceled" | "finished" (already done, nothing to cancel) | "missing". The prompt is dropped at once."""
        rows = await self._all(
            "UPDATE jobs SET status = 'canceled', finished_at = now(), request = '{}'::jsonb, result = NULL, lease_until = NULL "
            "WHERE id = %s AND owner = %s AND status IN ('queued','running') AND expires_at > now() RETURNING id", [job_id, owner])
        if rows:
            return "canceled"
        return "finished" if await self.get(owner, job_id) else "missing"

    async def claim(self, lease_s: float) -> dict[str, Any] | None:
        rows = await self._all(
            """UPDATE jobs SET status = 'running', started_at = coalesce(started_at, now()), attempts = attempts + 1,
                       lease_until = now() + %s * interval '1 second'
                WHERE id = (SELECT id FROM jobs WHERE status = 'queued' AND expires_at > now()
                            ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1)
                RETURNING id, owner, status, request, headers, principal, result, error, attempts, created_at, started_at, finished_at, expires_at""", [lease_s])
        return rows[0] if rows else None

    async def finish(self, job_id: str, *, result: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> bool:
        """Record the outcome unless the job was canceled meanwhile (then the result is dropped)."""
        rows = await self._all(
            "UPDATE jobs SET status = %s, result = %s, error = %s, finished_at = now(), lease_until = NULL, request = '{}'::jsonb "
            "WHERE id = %s AND status = 'running' RETURNING id",
            ["succeeded" if error is None else "failed", Jsonb(result) if result is not None else None,
             Jsonb(error) if error is not None else None, job_id])
        return bool(rows)

    async def release(self, job_id: str, *, spent_attempt: bool = True) -> None:
        """Put a running job back in the queue (shutdown, load shed, or a failure worth retrying)."""
        await self._all(
            "UPDATE jobs SET status = 'queued', lease_until = NULL, attempts = attempts - %s WHERE id = %s AND status = 'running' RETURNING id",
            [0 if spent_attempt else 1, job_id])

    async def maintain(self, max_attempts: int) -> dict[str, int]:
        """Requeue jobs whose lease lapsed, fail those out of attempts, delete expired ones."""
        out: dict[str, int] = {}
        out["requeued"] = len(await self._all(
            "UPDATE jobs SET status = 'queued', lease_until = NULL WHERE status = 'running' AND lease_until < now() AND attempts < %s RETURNING id", [max_attempts]))
        out["failed"] = len(await self._all(
            "UPDATE jobs SET status = 'failed', finished_at = now(), lease_until = NULL, request = '{}'::jsonb, "
            "error = %s WHERE status = 'running' AND lease_until < now() AND attempts >= %s RETURNING id",
            [Jsonb({"type": "worker_lost", "message": "the worker running this job stopped and the attempt limit was reached"}), max_attempts]))
        out["expired"] = len(await self._all("DELETE FROM jobs WHERE expires_at < now() RETURNING id"))
        return out

    async def depth(self) -> tuple[int, int]:
        rows = await self._all("SELECT count(*) FILTER (WHERE status = 'queued') AS q, count(*) FILTER (WHERE status = 'running') AS r FROM jobs")
        return (int(rows[0]["q"]), int(rows[0]["r"])) if rows else (0, 0)


# What running a job gives back: ("ok", completion body) | ("error", {"status", "body"}) | ("busy", None, the gateway is at capacity)
RunResult = tuple[str, Any]
Runner = Callable[[dict[str, Any]], Awaitable[RunResult]]


class JobWorker:
    def __init__(self, store: JobStore, run: Runner, settings: Settings) -> None:
        self.store, self._run, self._s = store, run, settings
        self.wake = asyncio.Event()
        self.queued = 0  # last count, for the queue-depth gauge
        self.running = 0
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def lease_s(self) -> float:
        return self._s.jobs_deadline_s + 60.0

    async def run_forever(self) -> None:
        last_maint = 0.0
        loop = asyncio.get_running_loop()
        while True:
            try:
                if loop.time() - last_maint > 30.0:
                    last_maint = loop.time()
                    done = await self.store.maintain(self._s.jobs_max_attempts)
                    if any(done.values()):
                        log.info("jobs maintenance: %s", done)
                    self.queued, _ = await self.store.depth()
                while len(self._tasks) < self._s.jobs_workers:
                    job = await self.store.claim(self.lease_s)
                    if job is None:
                        break
                    task = asyncio.create_task(self._one(job))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
                self.running = len(self._tasks)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("job worker could not reach the database; retrying", exc_info=True)
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=self._s.jobs_poll_s)
            except TimeoutError:
                pass
            self.wake.clear()

    async def stop(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _one(self, job: dict[str, Any]) -> None:
        jid = job["id"]
        try:
            status, payload = await asyncio.wait_for(self._run(job), timeout=self._s.jobs_deadline_s)
        except asyncio.CancelledError:  # shutting down: hand the job back so another worker (or this one, restarted) takes it
            await asyncio.shield(self._safely(self.store.release(jid)))
            raise
        except TimeoutError:
            await self._safely(self.store.finish(jid, error={"type": "timeout", "message": f"the job did not finish within {self._s.jobs_deadline_s:g} s"}))
            return
        except Exception as e:
            log.exception("job %s failed unexpectedly", jid)
            if job["attempts"] < self._s.jobs_max_attempts:
                await self._safely(self.store.release(jid))
            else:
                await self._safely(self.store.finish(jid, error={"type": "internal_error", "message": f"{type(e).__name__}"}))
            return
        if status == "busy":  # the gateway is at capacity: not this job's fault and not an attempt
            await self._safely(self.store.release(jid, spent_attempt=False))
            await asyncio.sleep(1.0)
            return
        if status == "ok":
            await self._safely(self.store.finish(jid, result=payload))
        else:
            await self._safely(self.store.finish(jid, error={"type": "request_failed", "status": payload["status"], **_error_of(payload["body"])}))

    @staticmethod
    async def _safely(coro: Awaitable[Any]) -> None:
        try:
            await coro
        except Exception:
            log.exception("could not record a job's state")


def _error_of(body: Any) -> dict[str, Any]:
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, dict):
        return {"message": str(err.get("message", ""))[:500], "code": err.get("code")}
    return {"message": "the request failed"}


def _err(status: int, message: str, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    kind = "invalid_request_error" if status < 500 else "server_error"
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status_code=status, headers=headers or {})


def build_router(settings: Settings, authenticate: Callable[[Request], Awaitable[Any]], key_hash_of: Callable[[Request], str | None]) -> APIRouter:
    """`authenticate(request)` returns a Principal or raises AuthError; `key_hash_of(request)` is the hash of the API key used, if any."""
    router = APIRouter(prefix="/v1/jobs", tags=["jobs"])

    def rt(request: Request) -> Any:
        return request.app.state.rt

    async def who(request: Request) -> Any | JSONResponse:
        try:
            return await authenticate(request)
        except AuthError as e:
            return JSONResponse({"error": {"message": e.description, "type": e.error, "code": e.error}}, status_code=e.status, headers=e.headers)

    def jobs(request: Request) -> tuple[JobStore, JobWorker] | None:
        r = rt(request)
        return (r.jobs.store, r.jobs) if getattr(r, "jobs", None) is not None else None

    @router.post("")
    async def submit(req: ChatRequest, request: Request):
        principal = await who(request)
        if isinstance(principal, JSONResponse):
            return principal
        found = jobs(request)
        if found is None:
            return _err(503, "async jobs need a database", "jobs_unavailable")
        store, worker = found
        if req.stream:
            return _err(400, "stream is not supported for jobs; poll GET /v1/jobs/{id} instead", "invalid_request")
        if not req.messages:
            return _err(400, "messages must not be empty", "invalid_request")
        h = {k.lower(): v for k, v in request.headers.items()}
        idem = h.get("idempotency-key")
        if idem and not (1 <= len(idem) <= 200 and idem.isprintable()):
            return _err(400, "Idempotency-Key must be 1 to 200 printable characters", "invalid_request")
        snapshot = {
            "name": principal.name, "key_id": principal.key_id, "auth_method": principal.auth_method, "allowed_models": principal.allowed_models,
            "rate_limit_per_min": principal.rate_limit_per_min, "user_id": principal.user_id, "eval_sampling": principal.eval_sampling,
            "key_hash": key_hash_of(request) if principal.auth_method == "api_key" else None,
        }
        if req.model and req.model not in ("auto", "") and principal.allowed_models and req.model not in principal.allowed_models:
            return _err(403, f"This credential may not use model {req.model}", "forbidden_model")
        outcome, row = await store.submit(
            job_id=new_job_id(), owner=owner_of(principal), request=json.loads(req.model_dump_json(exclude_none=True)),
            headers={k: h[k] for k in PASS_HEADERS if k in h}, principal=snapshot, idem=idem, ttl_h=settings.jobs_ttl_h,
            max_active=settings.jobs_max_active_per_user, max_queued=settings.jobs_max_queued)
        if outcome == "owner_limit":
            return _err(429, f"You already have {settings.jobs_max_active_per_user} jobs queued or running; wait for one to finish or cancel one", "too_many_jobs", {"Retry-After": "10"})
        if outcome == "queue_full":
            return _err(503, "The job queue is full. Retry later.", "queue_full", {"Retry-After": "30"})
        assert row is not None
        worker.wake.set()
        return JSONResponse(public_view(row), status_code=200 if outcome == "replay" else 202,
                            headers={"location": f"/v1/jobs/{row['id']}", **({"x-gateway-idempotent-replay": "true"} if outcome == "replay" else {})})

    @router.get("")
    async def list_jobs(request: Request):
        principal = await who(request)
        if isinstance(principal, JSONResponse):
            return principal
        found = jobs(request)
        if found is None:
            return _err(503, "async jobs need a database", "jobs_unavailable")
        return {"object": "list", "data": [public_view(r) for r in await found[0].list(owner_of(principal))]}

    @router.get("/{job_id}")
    async def get_job(job_id: str, request: Request):
        principal = await who(request)
        if isinstance(principal, JSONResponse):
            return principal
        found = jobs(request)
        if found is None:
            return _err(503, "async jobs need a database", "jobs_unavailable")
        row = await found[0].get(owner_of(principal), job_id)
        return public_view(row) if row else _err(404, "no such job", "not_found")  # someone else's job looks the same as none

    @router.delete("/{job_id}")
    async def cancel_job(job_id: str, request: Request):
        principal = await who(request)
        if isinstance(principal, JSONResponse):
            return principal
        found = jobs(request)
        if found is None:
            return _err(503, "async jobs need a database", "jobs_unavailable")
        res = await found[0].cancel(owner_of(principal), job_id)
        if res == "missing":
            return _err(404, "no such job", "not_found")
        if res == "finished":
            return _err(409, "the job has already finished", "already_finished")
        row = await found[0].get(owner_of(principal), job_id)
        return public_view(row) if row else {"id": job_id, "object": "job", "status": "canceled"}

    return router
