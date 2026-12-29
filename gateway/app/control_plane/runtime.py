"""Running a tick: lease, run record, graph, status (ADR 0002).

`start` takes the lease and returns at once with the work running in the background; `tick` waits for it. A tick
that cannot get the lease does nothing, so the cron job can fire as often as it likes.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .. import observability
from .graph import CPContext, CPState, Node, build_graph
from .store import ControlPlaneStore

log = logging.getLogger("gateway.control_plane")

LEASE_SLACK_S = 60.0


@dataclass
class TickResult:
    run_id: int | None
    status: str  # started | completed | partial | failed | busy | paused


class ControlPlane:
    def __init__(self, ctx: CPContext, extra_nodes: list[tuple[str, Node]] | None = None) -> None:
        self.ctx = ctx
        self.holder = "gw-" + uuid.uuid4().hex[:8]
        self._graph = build_graph(ctx, extra_nodes)
        self._tasks: dict[int, asyncio.Task[TickResult]] = {}

    @property
    def store(self) -> ControlPlaneStore:
        return self.ctx.store

    async def paused(self) -> bool:
        """The pause kill switch (ticket #78). A run already in progress finishes; no new one starts."""
        flags = self.ctx.extras.get("flags")
        return bool(flags is not None and (await flags.current()).control_plane_paused)

    async def start(self, trigger: str = "cron") -> TickResult:
        if await self.paused():
            return TickResult(None, "paused")
        await self.store.fail_stale_runs(2 * self.ctx.budget_s + LEASE_SLACK_S)
        if not await self.store.acquire_lease(self.holder, self.ctx.budget_s + LEASE_SLACK_S):
            return TickResult(None, "busy")
        try:
            run_id = await self.store.start_run(trigger)
        except Exception:
            await self.store.release_lease(self.holder)
            raise
        task = asyncio.create_task(self._run(run_id))
        self._tasks[run_id] = task
        task.add_done_callback(lambda _t: self._tasks.pop(run_id, None))
        return TickResult(run_id, "started")

    async def tick(self, trigger: str = "manual") -> TickResult:
        """Start a tick and wait for it to finish."""
        started = await self.start(trigger)
        if started.run_id is None:
            return started
        return await self._tasks[started.run_id]

    async def _run(self, run_id: int) -> TickResult:
        self.ctx.begin()
        state: CPState = {"run_id": run_id, "stats": {}, "nodes_done": [], "stop": False}
        try:
            final: dict[str, Any] = await asyncio.wait_for(
                self._graph.ainvoke(state), timeout=self.ctx.budget_s + LEASE_SLACK_S / 2
            )
            stats = final.get("stats", {})
            status = "partial" if final.get("stop") else "completed"
            if final.get("stop"):
                stats = {**stats, "stopped_at": final.get("stopped_at")}
                await self.store.update_run(run_id, nodes_done=final.get("nodes_done", []), stats=stats)
            err = "; ".join(f"{k}: {v}" for k, v in (stats.get("errors") or {}).items()) or None
            await self.store.finish_run(run_id, "failed" if err else status, err)
            return TickResult(run_id, "failed" if err else status)
        except Exception as e:
            log.exception("control plane run %s failed", run_id)
            observability.capture("control plane run failed", tags={"where": "control_plane"}, exc=e)
            await self.store.finish_run(run_id, "failed", f"{type(e).__name__}: {e}"[:300])
            return TickResult(run_id, "failed")
        finally:
            await self.store.release_lease(self.holder)

    async def status(self) -> dict[str, Any]:
        runs = await self.store.recent_runs(10)
        holder = await self.store.lease_holder()
        wm_at, _ = await self.store.get_watermark()
        done = [r for r in runs if r["status"] == "completed" and r["finished_at"]]
        last_ok = max((r["finished_at"] for r in done), default=None)
        age_h = (datetime.now(UTC) - last_ok).total_seconds() / 3600 if last_ok else None
        stale = age_h is None or age_h > self.ctx.stale_after_h  # never completed counts as stale
        return {"running": holder is not None, "paused": await self.paused(), "watermark": wm_at.isoformat(),
                "last_success_at": last_ok.isoformat() if last_ok else None, "stale": stale,
                "stale_after_h": self.ctx.stale_after_h, "runs": [
            {**r, "started_at": r["started_at"].isoformat(),
             "finished_at": r["finished_at"].isoformat() if r["finished_at"] else None} for r in runs]}
