"""Read models for the dashboard: what the control plane has learned, shaped for display (ADR 0001: the dashboard
only reads through the gateway API)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from ..policy import Policy
from .analysis import golden_quality, quality_cells
from .stats import Cell, length_score_correlation
from .store import ControlPlaneStore


def _cell(c: Cell) -> dict[str, Any]:
    return {"n": c.n, "mean": c.mean, "low": c.lo, "high": c.hi, "sufficient": c.sufficient}


async def quality_report(store: ControlPlaneStore, policy: Policy) -> dict[str, Any]:
    cfg = policy.evaluation
    rows = await store.scores_for()
    gold = [r for r in rows if r["evaluator"] == "golden"]
    version = max({r["dataset_version"] for r in gold if r["dataset_version"]}, default=None)
    held = golden_quality(rows, min_samples=cfg.min_samples, split="heldout", version=version)
    allg = golden_quality(rows, min_samples=cfg.min_samples, version=version)
    cells = quality_cells([r for r in rows if r["source"] == "traffic"], min_samples=cfg.min_samples)
    calib = {(c["evaluator"], c["version"]): c for c in await store.calibration()}
    out_golden = [
        {"task": t, "model": m, "all": _cell(c), "heldout": _cell(held[(t, m)]) if (t, m) in held else None}
        for (t, m), c in sorted(allg.items())
    ]
    traffic = []
    for (task, model, ev, ver), c in cells.items():
        k = calib.get((ev, ver))
        traffic.append({"task": task, "model": model, "evaluator": ev, "version": ver, **_cell(c),
                        "trusted": None if not ev.startswith("judge:") else bool(
                            k and k["kappa"] is not None and k["kappa"] >= cfg.kappa_floor)})
    by_ev: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for r in await store.judge_lengths():
        by_ev[r["evaluator"]].append((r["len"], r["score"]))
    length_bias = [
        {"evaluator": ev, "n": len(v), "correlation": length_score_correlation([x for x, _ in v], [y for _, y in v])
         if len(v) >= 10 else None}
        for ev, v in sorted(by_ev.items())
    ]
    return {
        "datasetVersion": version, "minSamples": cfg.min_samples, "kappaFloor": cfg.kappa_floor,
        "golden": out_golden, "traffic": traffic,
        "calibration": [{**c, "computed_at": c["computed_at"].isoformat()} for c in calib.values()],
        "validators": [t for t in traffic if t["evaluator"] == "validator"],
        "lengthBias": length_bias,
    }


async def regret_report(store: ControlPlaneStore) -> dict[str, Any]:
    reg = await store.get_state("cost_regret") or {}
    audit = await store.audit_counts(7)
    return {"regret": reg or None, "audit": audit}
