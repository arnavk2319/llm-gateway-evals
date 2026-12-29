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

    async def delete_state(self, key: str) -> None:
        await self._exec("DELETE FROM control_plane_state WHERE key = %s", (key,))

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
                      s.attempt_count, s.fell_back, s.overhead_ms::float AS overhead_ms, s.user_id, s.created_at,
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

    async def prune_old(self, days: int, *, batch: int = 5000, max_batches: int = 10) -> dict[str, int]:
        """Retention (ticket #31): delete what is older than `days`, in batches so one tick never holds a long lock.
        Spans carry their attempts, scores and captured content with them (ON DELETE CASCADE). A span a person gave a
        label to is kept: those labels calibrate the judges. Audit records (kind admin_action) are never pruned. Runs go once they have no spans. 0 keeps everything."""
        out = {"spans": 0, "runs": 0, "log_events": 0, "auth_tokens": 0}
        if days <= 0:
            return out
        for _ in range(max_batches):
            n = await self._exec(
                """DELETE FROM spans WHERE span_id IN (
                       SELECT s.span_id FROM spans s
                       WHERE s.created_at < now() - make_interval(days => %s)
                         AND NOT EXISTS (SELECT 1 FROM human_labels h WHERE h.span_id = s.span_id)
                       LIMIT %s)""", (days, batch))
            out["spans"] += n
            if n < batch:
                break
        out["runs"] = await self._exec(
            """DELETE FROM runs r WHERE r.last_span_at < now() - make_interval(days => %s)
                 AND NOT EXISTS (SELECT 1 FROM spans s WHERE s.run_id = r.run_id)""", (days,))
        for _ in range(max_batches):
            n = await self._exec(
                "DELETE FROM log_events WHERE id IN (SELECT id FROM log_events WHERE ts < now() - make_interval(days => %s) "
                "AND kind <> 'admin_action' LIMIT %s)",
                (days, batch))
            out["log_events"] += n
            if n < batch:
                break
        out["auth_tokens"] = await self._exec("DELETE FROM auth_tokens WHERE expires_at < now() - interval '7 days'")
        return out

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

    # ---- human labels and judge calibration ----------------------------------------------------------

    async def add_label(self, *, span_id: str, task_type: str, rater: str, score: int, note: str | None) -> bool:
        """Record (or replace) one rater's 1..5 score for a span. False when the span does not exist."""
        n = await self._exec(
            """INSERT INTO human_labels (span_id, task_type, rater, score, note)
               SELECT %s, %s, %s, %s, %s WHERE EXISTS (SELECT 1 FROM spans WHERE span_id = %s)
               ON CONFLICT (span_id, rater) WHERE span_id IS NOT NULL
               DO UPDATE SET score = EXCLUDED.score, note = EXCLUDED.note, created_at = now()""",
            (span_id, task_type, rater, score, note, span_id),
        )
        return n > 0

    async def label_queue(self, limit: int) -> list[dict[str, Any]]:
        """Judged spans nobody has labelled yet, oldest first, with their captured content (consented users only)."""
        return await self._all(
            """SELECT DISTINCT ON (e.span_id) e.span_id, e.task_type, e.model, e.evaluator, e.score AS judge_score,
                      c.messages, c.reply, c.tool_calls
               FROM eval_scores e JOIN span_content c ON c.span_id = e.span_id
               WHERE e.evaluator LIKE 'judge:%%' AND e.source = 'traffic'
                 AND NOT EXISTS (SELECT 1 FROM human_labels h WHERE h.span_id = e.span_id)
               ORDER BY e.span_id, e.created_at LIMIT %s""",
            (limit,),
        )

    async def judge_vs_human(self) -> list[dict[str, Any]]:
        """(judge evaluator, version, judge score on the 1..5 scale, mean human score) for every labelled, judged span."""
        return await self._all(
            """SELECT e.evaluator, e.evaluator_version AS version,
                      round(e.score * 4 + 1)::int AS judge, round(avg(h.score))::int AS human
               FROM eval_scores e JOIN human_labels h ON h.span_id = e.span_id
               WHERE e.evaluator LIKE 'judge:%%' AND e.score IS NOT NULL
               GROUP BY e.span_id, e.evaluator, e.evaluator_version, e.score""",
        )

    async def write_calibration(self, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            await self._exec(
                """INSERT INTO judge_calibration (evaluator, version, n, kappa, spearman)
                   VALUES (%(evaluator)s, %(version)s, %(n)s, %(kappa)s, %(spearman)s)
                   ON CONFLICT (evaluator, version) DO UPDATE
                   SET n = EXCLUDED.n, kappa = EXCLUDED.kappa, spearman = EXCLUDED.spearman, computed_at = now()""",
                r,
            )

    async def calibration(self) -> list[dict[str, Any]]:
        return await self._all(
            "SELECT evaluator, version, n, kappa, spearman, computed_at FROM judge_calibration ORDER BY evaluator, version"
        )

    async def audit_counts(self, days: int) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT task_type, verdict, count(*)::int AS n FROM eval_scores
               WHERE evaluator = 'route_audit' AND created_at > now() - make_interval(days => %s)
               GROUP BY 1, 2 ORDER BY 1, 2""",
            (days,),
        )

    async def judge_lengths(self) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT e.evaluator, e.score::float AS score, length(coalesce(c.reply, ''))::float AS len
               FROM eval_scores e JOIN span_content c ON c.span_id = e.span_id
               WHERE e.evaluator LIKE 'judge:%%' AND e.score IS NOT NULL"""
        )

    # ---- the policy loop ----------------------------------------------------------------------------

    async def replay_traffic(self, *, days: int, limit: int, since: Any = None) -> list[dict[str, Any]]:
        """Recent external requests with the profile the router saw, newest first, for offline replay and shadow."""
        return await self._all(
            """SELECT profile, task_type, model, prompt_tokens, completion_tokens, created_at FROM spans
               WHERE origin = 'external' AND status = 'ok' AND profile IS NOT NULL AND model IS NOT NULL
                 AND created_at > coalesce(%s::timestamptz, now() - make_interval(days => %s))
               ORDER BY created_at DESC LIMIT %s""",
            (since, days, limit),
        )

    async def shadow_candidates(self, *, days: int, limit: int) -> list[dict[str, Any]]:
        """Captured requests (opted-in users, not expired) with the scores their replies got, for shadow calls."""
        return await self._all(
            """SELECT s.span_id, s.profile, s.task_type, s.model, c.messages, c.reply,
                      (SELECT jsonb_object_agg(e.evaluator, e.score) FROM eval_scores e
                        WHERE e.span_id = s.span_id AND e.score IS NOT NULL
                          AND (e.evaluator = 'validator' OR e.evaluator LIKE 'judge:%%')) AS scores
               FROM spans s JOIN span_content c ON c.span_id = s.span_id
               WHERE s.origin = 'external' AND s.status = 'ok' AND s.profile IS NOT NULL AND s.model IS NOT NULL
                 AND c.expires_at > now() AND s.created_at > now() - make_interval(days => %s)
               ORDER BY s.created_at DESC LIMIT %s""",
            (days, limit),
        )

    async def served_stats(self, canary_version: int, since: Any) -> list[dict[str, Any]]:
        """Per policy status served ('active' or 'canary'): requests, errors, fallbacks, p95 latency, validator quality."""
        return await self._all(
            """SELECT s.policy_status_served AS served, count(*)::int AS n,
                      (count(*) FILTER (WHERE s.status <> 'ok'))::int AS errors,
                      (count(*) FILTER (WHERE s.fell_back))::int AS fallbacks,
                      percentile_cont(0.95) WITHIN GROUP (ORDER BY s.latency_ms) AS p95,
                      (count(v.score))::int AS q_n, avg(v.score)::float AS q_mean
               FROM spans s LEFT JOIN eval_scores v ON v.span_id = s.span_id AND v.evaluator = 'validator'
               WHERE s.origin = 'external' AND s.created_at > %s
                 AND (s.policy_status_served = 'active' OR (s.policy_status_served = 'canary' AND s.policy_version = %s))
               GROUP BY 1""",
            (since, canary_version),
        )

    async def served_cost_by_task(self, canary_version: int, since: Any) -> list[dict[str, Any]]:
        return await self._all(
            """SELECT policy_status_served AS served, coalesce(task_type, '(none)') AS task, count(*)::int AS n,
                      coalesce(avg(shadow_cost_usd), 0)::float AS cost
               FROM spans WHERE origin = 'external' AND status = 'ok' AND created_at > %s
                 AND (policy_status_served = 'active' OR (policy_status_served = 'canary' AND policy_version = %s))
               GROUP BY 1, 2""",
            (since, canary_version),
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
