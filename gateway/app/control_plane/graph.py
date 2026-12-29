"""The control plane graph (ARCHITECTURE.md section 3): measure what the hot path logged.

    collect_window -> enrich -> [evaluation nodes] -> commit

State is small and rebuilt every tick. Durability comes from idempotent nodes and the watermark, which `commit`
advances only after a window has been fully processed (ADR 0002): a tick that stops early re-reads the same window
next time and writes nothing twice.
"""

from __future__ import annotations

import itertools
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

from .. import observability
from .stats import percentile
from .store import ControlPlaneStore

log = logging.getLogger("gateway.control_plane")

Node = Callable[["CPState"], Awaitable[dict[str, Any]]]


class CPState(TypedDict, total=False):
    run_id: int
    spans: list[dict[str, Any]]
    next_watermark: tuple[datetime, str] | None
    stats: dict[str, Any]
    nodes_done: list[str]
    stop: bool
    stopped_at: str | None


@dataclass
class CPContext:
    """What every node may use. `clock` is injectable so tests can run out the time budget."""

    store: ControlPlaneStore
    max_spans: int = 500
    settle_s: float = 5.0
    budget_s: float = 240.0
    stale_after_h: float = 2.0
    retention_days: int = 30  # spans, runs and log events older than this are deleted at the end of a tick; 0 keeps all
    clock: Callable[[], float] = time.monotonic
    started: float = 0.0
    extras: dict[str, Any] = field(default_factory=dict)  # providers, policy, sink, ... for later nodes

    def begin(self) -> None:
        self.started = self.clock()

    def time_left(self) -> float:
        return self.budget_s - (self.clock() - self.started)

    def out_of_time(self) -> bool:
        return self.time_left() <= 0


def guarded(ctx: CPContext, name: str, fn: Node, persist: Callable[[CPState], Awaitable[None]]) -> Node:
    """Skip a node once the budget is spent (and say where we stopped); record each finished node."""

    async def run(state: CPState) -> dict[str, Any]:
        if state.get("stop"):
            return {}
        if ctx.out_of_time():
            return {"stop": True, "stopped_at": name}
        try:
            out = await fn(state)
        except Exception as e:
            log.exception("control plane node %s failed", name)
            observability.capture(f"control plane node {name} failed", tags={"where": "control_plane"}, exc=e)
            stats = {**state.get("stats", {}), "errors": {**state.get("stats", {}).get("errors", {}), name: str(e)[:200]}}
            return {"stats": stats, "stop": True, "stopped_at": name}
        merged = {**state, **out}
        if not out.get("stop"):
            merged["nodes_done"] = [*state.get("nodes_done", []), name]
            out = {**out, "nodes_done": merged["nodes_done"]}
        await persist(merged)  # type: ignore[arg-type]
        return out

    return run


# ---- nodes --------------------------------------------------------------------------------------------------

def make_core_nodes(ctx: CPContext) -> dict[str, Node]:
    store = ctx.store

    async def collect_window(state: CPState) -> dict[str, Any]:
        wm_at, wm_id = await store.get_watermark()
        spans = await store.spans_after(wm_at, wm_id, ctx.max_spans, settle_s=ctx.settle_s)
        last = (spans[-1]["created_at"], spans[-1]["span_id"]) if spans else None
        stats = {**state.get("stats", {}), "collected": len(spans),
                 "window_from": wm_at.isoformat() if spans else None,
                 "window_to": spans[-1]["created_at"].isoformat() if spans else None}
        return {"spans": spans, "next_watermark": last, "stats": stats}

    async def enrich(state: CPState) -> dict[str, Any]:
        cells: dict[tuple[str, str], dict[str, Any]] = {}
        for s in state.get("spans", []):
            key = (s["task_type"] or "(none)", s["model"] or "(none)")
            c = cells.setdefault(key, {"n": 0, "errors": 0, "fallbacks": 0, "lat": [], "shadow": 0.0, "tokens": 0})
            c["n"] += 1
            c["errors"] += s["status"] != "ok"
            c["fallbacks"] += bool(s["fell_back"])
            if s["latency_ms"] is not None:
                c["lat"].append(float(s["latency_ms"]))
            c["shadow"] += s["shadow_cost_usd"] or 0.0
            c["tokens"] += (s["prompt_tokens"] or 0) + (s["completion_tokens"] or 0)
        out = []
        for (task, model), c in sorted(cells.items()):
            lat = sorted(c["lat"])
            out.append({
                "task_type": task, "model": model, "n": c["n"], "error_rate": c["errors"] / c["n"],
                "fallback_rate": c["fallbacks"] / c["n"], "shadow_cost_usd": round(c["shadow"], 8),
                "tokens": c["tokens"], "p50_ms": percentile(lat, 0.5) if lat else None,
                "p95_ms": percentile(lat, 0.95) if lat else None,
            })
        origins: dict[str, int] = {}
        for s in state.get("spans", []):
            origins[s["origin"]] = origins.get(s["origin"], 0) + 1
        stats = {**state.get("stats", {}), "cells": out[:100], "origins": origins,
                 "with_content": sum(1 for s in state.get("spans", []) if s["has_content"])}
        return {"stats": stats}

    async def commit(state: CPState) -> dict[str, Any]:
        nxt = state.get("next_watermark")
        if nxt is not None:
            await store.set_watermark(nxt[0], nxt[1])
        purged = await store.purge_expired_content()
        pruned = await store.prune_old(ctx.retention_days)
        return {"stats": {**state.get("stats", {}), "watermark_advanced": nxt is not None, "purged_content": purged, "pruned": pruned}}

    return {"collect_window": collect_window, "enrich": enrich, "commit": commit}


def build_graph(ctx: CPContext, extra: list[tuple[str, Node]] | None = None):
    """collect_window, enrich, any extra evaluation nodes (in order), then commit."""
    core = make_core_nodes(ctx)

    async def persist(state: CPState) -> None:
        if state.get("run_id"):
            await ctx.store.update_run(state["run_id"], nodes_done=state.get("nodes_done", []),
                                       stats=state.get("stats", {}))

    ordered: list[tuple[str, Node]] = [("collect_window", core["collect_window"]), ("enrich", core["enrich"]),
                                       *(extra or []), ("commit", core["commit"])]
    g = StateGraph(CPState)
    for name, fn in ordered:
        g.add_node(name, guarded(ctx, name, fn, persist))  # type: ignore[call-overload]
    g.add_edge(START, ordered[0][0])
    for (a, _), (b, _) in itertools.pairwise(ordered):
        g.add_edge(a, b)
    g.add_edge(ordered[-1][0], END)
    return g.compile()
