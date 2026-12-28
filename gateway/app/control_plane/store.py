"""All SQL the control plane runs. It shares the gateway's connection pool (see sinks.PostgresSink.pool).

Writes are idempotent: scores are unique per (span, evaluator, version), the watermark moves only forward, and a
tick holds a lease so two instances never work the same window.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

LEASE_KEY = "lease"
WATERMARK_KEY = "spans_watermark"

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


class ControlPlaneStore:
    def __init__(self, pool: Any) -> None:
        self._pool = pool

    async def _all(self, query: str, params: Any = ()) -> list[dict[str, Any]]:
        async with self._pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(query, params)
            return await cur.fetchall() if cur.description else []

    async def _exec(self, query: str, params: Any = ()) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(query, params)
            return cur.rowcount

    # ---- lease: one tick at a time, across instances -----------------------------------------------

    async def acquire_lease(self, holder: str, ttl_s: float) -> bool:
        """Take the lease if it is free or expired. A row, not a session lock: session locks do not survive
        transaction-mode poolers such as Neon's."""
        expires = datetime.now(UTC) + timedelta(seconds=ttl_s)
        rows = await self._all(
            """INSERT INTO control_plane_state (key, value) VALUES (%s, %s)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
               WHERE (control_plane_state.value->>'expires_at')::timestamptz < now()
               RETURNING key""",
            (LEASE_KEY, Jsonb({"holder": holder, "expires_at": expires.isoformat()})),
        )
        return bool(rows)

    async def release_lease(self, holder: str) -> None:
        await self._exec(
            "DELETE FROM control_plane_state WHERE key = %s AND value->>'holder' = %s", (LEASE_KEY, holder)
        )

    async def lease_holder(self) -> str | None:
        rows = await self._all(
            "SELECT value FROM control_plane_state WHERE key = %s AND (value->>'expires_at')::timestamptz > now()",
            (LEASE_KEY,),
        )
        return rows[0]["value"]["holder"] if rows else None

    # ---- watermark and other small state ------------------------------------------------------------

    async def get_watermark(self) -> tuple[datetime, str]:
        rows = await self._all("SELECT value FROM control_plane_state WHERE key = %s", (WATERMARK_KEY,))
        if not rows:
            return EPOCH, ""
        v = rows[0]["value"]
        return datetime.fromisoformat(v["created_at"]), v["span_id"]

    async def set_watermark(self, created_at: datetime, span_id: str) -> None:
        """Moves forward only: a slow tick finishing late cannot move it back."""
        await self._exec(
            """INSERT INTO control_plane_state (key, value) VALUES (%s, %s)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()
               WHERE ((control_plane_state.value->>'created_at')::timestamptz, control_plane_state.value->>'span_id')
                     < ((EXCLUDED.value->>'created_at')::timestamptz, EXCLUDED.value->>'span_id')""",
            (WATERMARK_KEY, Jsonb({"created_at": created_at.isoformat(), "span_id": span_id})),
        )

    async def get_state(self, key: str) -> dict[str, Any] | None:
        rows = await self._all("SELECT value FROM control_plane_state WHERE key = %s", (key,))
        return rows[0]["value"] if rows else None

    async def set_state(self, key: str, value: dict[str, Any]) -> None:
        await self._exec(
            """INSERT INTO control_plane_state (key, value) VALUES (%s, %s)
               ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
            (key, Jsonb(value)),
        )

    # ---- runs ---------------------------------------------------------------------------------------

    async def start_run(self, trigger: str) -> int:
        rows = await self._all("INSERT INTO control_plane_runs (trigger) VALUES (%s) RETURNING id", (trigger,))
        return int(rows[0]["id"])

    async def update_run(self, run_id: int, *, nodes_done: list[str], stats: dict[str, Any]) -> None:
        await self._exec(
            "UPDATE control_plane_runs SET nodes_done = %s, stats = %s WHERE id = %s",
            (nodes_done, Jsonb(stats), run_id),
        )

    async def finish_run(self, run_id: int, status: str, error: str | None = None) -> None:
        await self._exec(
            "UPDATE control_plane_runs SET status = %s, finished_at = now(), error = %s WHERE id = %s",
            (status, error, run_id),
        )

    async def recent_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT id, trigger, status, started_at, finished_at, nodes_done, stats, error "
            "FROM control_plane_runs ORDER BY id DESC LIMIT %s",
            (limit,),
        )

    async def fail_stale_runs(self, older_than_s: float) -> int:
        """A run left 'running' by a killed process is marked failed so the dashboard does not show it forever."""
        return await self._exec(
            "UPDATE control_plane_runs SET status = 'failed', finished_at = now(), error = 'process stopped' "
            "WHERE status = 'running' AND started_at < now() - make_interval(secs => %s)",
            (older_than_s,),
        )

    # ---- spans --------------------------------------------------------------------------------------

    async def spans_after(
        self, created_at: datetime, span_id: str, limit: int, *, settle_s: float = 0.0
    ) -> list[dict[str, Any]]:
        """Spans after the watermark, oldest first. `settle_s` leaves the newest seconds alone so a span whose event
        write is still in flight is not skipped over."""
        return await self._all(
            """SELECT s.span_id, s.run_id, s.parent_span_id, s.origin, s.node_role, s.task_type, s.complexity,
                      s.profile, s.policy_version, s.policy_status_served, s.provider, s.model, s.family,
                      s.route_reason, s.status, s.error_class, s.prompt_tokens, s.completion_tokens,
                      s.cost_usd::float AS cost_usd, s.shadow_cost_usd::float AS shadow_cost_usd, s.latency_ms,
                      s.attempt_count, s.fell_back, s.user_id, s.created_at,
                      (c.span_id IS NOT NULL) AS has_content
               FROM spans s LEFT JOIN span_content c ON c.span_id = s.span_id
               WHERE (s.created_at, s.span_id) > (%s, %s)
                 AND s.created_at <= now() - make_interval(secs => %s)
               ORDER BY s.created_at, s.span_id LIMIT %s""",
            (created_at, span_id, settle_s, limit),
        )

    async def contents(self, span_ids: list[str]) -> dict[str, dict[str, Any]]:
        if not span_ids:
            return {}
        rows = await self._all(
            "SELECT span_id, messages, reply, tool_calls, user_id FROM span_content "
            "WHERE span_id = ANY(%s) AND expires_at > now()",
            (span_ids,),
        )
        return {r["span_id"]: r for r in rows}

    async def purge_expired_content(self) -> int:
        return await self._exec("DELETE FROM span_content WHERE expires_at <= now()")

    # ---- scores -------------------------------------------------------------------------------------

    async def write_scores(self, scores: list[dict[str, Any]]) -> int:
        """Idempotent on (span_id, evaluator, evaluator_version). Returns how many rows were new."""
        new = 0
        if not scores:
            return 0
        async with self._pool.connection() as conn, conn.transaction():
            for s in scores:
                cur = await conn.execute(
                    """INSERT INTO eval_scores (span_id, evaluator, evaluator_version, score, verdict, rationale,
                                                task_type, model, source, item_id, dataset_version, split)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                       ON CONFLICT (span_id, evaluator, evaluator_version) DO NOTHING""",
                    (s["span_id"], s["evaluator"], s.get("evaluator_version", ""), s.get("score"), s.get("verdict"),
                     (s.get("rationale") or "")[:1000] or None, s.get("task_type"), s.get("model"),
                     s.get("source", "traffic"), s.get("item_id"), s.get("dataset_version"), s.get("split")),
                )
                new += cur.rowcount
        return new

    async def scores_for(
        self, *, evaluator_prefix: str | None = None, source: str | None = None, hours: int | None = None
    ) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT span_id, evaluator, evaluator_version, score, verdict, task_type, model, source, item_id,
                      dataset_version, split
               FROM eval_scores
               WHERE score IS NOT NULL
                 AND (%(prefix)s::text IS NULL OR evaluator LIKE %(prefix)s || '%%')
                 AND (%(source)s::text IS NULL OR source = %(source)s)
                 AND (%(hours)s::int IS NULL OR created_at > now() - make_interval(hours => %(hours)s))""",
            {"prefix": evaluator_prefix, "source": source, "hours": hours},
        )

    # ---- aggregates for analysis ----------------------------------------------------------------------

    async def traffic_cells(self, days: int) -> list[dict[str, Any]]:
        """Customer traffic per (task type, model): calls and token and shadow-cost sums."""
        return await self._all(
            """SELECT task_type, model, count(*)::int AS n,
                      coalesce(sum(prompt_tokens), 0)::float AS prompt_tokens,
                      coalesce(sum(completion_tokens), 0)::float AS completion_tokens,
                      coalesce(sum(shadow_cost_usd), 0)::float AS shadow_cost_usd
               FROM spans WHERE origin = 'external' AND status = 'ok' AND model IS NOT NULL
                 AND created_at > now() - make_interval(days => %s)
               GROUP BY task_type, model""",
            (days,),
        )

    async def internal_usage(self, hours: int) -> list[dict[str, Any]]:
        """What the gateway's own calls cost, per role."""
        return await self._all(
            """SELECT coalesce(node_role, '(none)') AS role, count(*)::int AS calls,
                      (count(*) FILTER (WHERE status <> 'ok'))::int AS errors,
                      coalesce(avg(latency_ms), 0)::float AS avg_ms,
                      coalesce(sum(shadow_cost_usd), 0)::float AS shadow_cost_usd,
                      coalesce(sum(coalesce(prompt_tokens, 0) + coalesce(completion_tokens, 0)), 0)::float AS tokens
               FROM spans WHERE origin = 'internal' AND created_at > now() - make_interval(hours => %s)
               GROUP BY 1 ORDER BY 1""",
            (hours,),
        )

    async def external_shadow_cost(self, hours: int) -> float:
        rows = await self._all(
            "SELECT coalesce(sum(shadow_cost_usd), 0)::float AS c FROM spans "
            "WHERE origin = 'external' AND created_at > now() - make_interval(hours => %s)",
            (hours,),
        )
        return float(rows[0]["c"])

    async def overhead_by_day(self, days: int) -> list[dict[str, Any]]:
        """Gateway overhead (time outside the provider call) per day: the trend self_monitor watches."""
        return await self._all(
            """SELECT date_trunc('day', created_at) AS day, count(*)::int AS n,
                      coalesce(avg(overhead_ms), 0)::float AS avg_overhead_ms,
                      coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY overhead_ms), 0)::float AS p95_overhead_ms
               FROM spans WHERE origin = 'external' AND overhead_ms IS NOT NULL
                 AND created_at > now() - make_interval(days => %s)
               GROUP BY 1 ORDER BY 1""",
            (days,),
        )

    async def scored_span_ids(self, evaluator: str, version: str, span_ids: list[str]) -> set[str]:
        if not span_ids:
            return set()
        rows = await self._all(
            "SELECT span_id FROM eval_scores WHERE evaluator = %s AND evaluator_version = %s AND span_id = ANY(%s)",
            (evaluator, version, span_ids),
        )
        return {r["span_id"] for r in rows}
