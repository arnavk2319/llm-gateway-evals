"""Turning scores and traffic into answers (ADR 0004, 0005): quality tables, route audit, cost regret.

Pure functions over plain rows, so they are tested without a database and reused by the policy optimizer.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from ..policy import ModelSpec, Policy
from ..pricing import list_cost
from .stats import Cell, summarize

GOLDEN = "golden"
QUALITY_TOLERANCE = 0.05  # a model "meets the bar" when within this of the best model on a task


def quality_cells(
    rows: Iterable[Mapping[str, Any]], *, min_samples: int, split: str | None = None
) -> dict[tuple[str, str, str, str], Cell]:
    """(task_type, model, evaluator, version) -> Cell. Golden and judged scores are never merged: the key carries
    the evaluator and its version, and golden rows can be limited to a split (heldout for gates)."""
    buckets: dict[tuple[str, str, str, str], list[float]] = defaultdict(list)
    for r in rows:
        if r["score"] is None or not r["task_type"] or not r["model"]:
            continue
        if split is not None and r.get("split") != split:
            continue
        buckets[(r["task_type"], r["model"], r["evaluator"], r["evaluator_version"])].append(float(r["score"]))
    return {k: summarize(v, min_samples=min_samples) for k, v in sorted(buckets.items())}


def golden_quality(
    rows: Iterable[Mapping[str, Any]], *, min_samples: int, split: str | None = None, version: str | None = None
) -> dict[tuple[str, str], Cell]:
    """(task_type, model) -> Cell of golden pass rates, for the newest dataset version unless one is named."""
    gold = [r for r in rows if r["evaluator"] == GOLDEN and r["source"] == "golden"]
    if version is None and gold:
        version = max({r["dataset_version"] for r in gold if r["dataset_version"]}, default=None)
    cells = quality_cells([r for r in gold if r["dataset_version"] == version], min_samples=min_samples, split=split)
    return {(t, m): c for (t, m, _e, _v), c in cells.items()}


# ---- route audit -----------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Audit:
    verdict: str  # ok | overkill | underpowered | wrong_capability | unknown
    detail: str

    @property
    def score(self) -> float | None:
        return None if self.verdict == "unknown" else (1.0 if self.verdict == "ok" else 0.0)


def _capable(m: ModelSpec, profile: Mapping[str, Any] | None) -> bool:
    p = profile or {}
    if p.get("needs_tools") and not m.capabilities.tools:
        return False
    if p.get("needs_json") and not m.capabilities.json_mode:
        return False
    return (p.get("context_tokens") or 0) + (p.get("expected_output_tokens") or 0) <= m.capabilities.max_context


def audit_decision(
    policy: Policy, span: Mapping[str, Any], golden: Mapping[tuple[str, str], Cell]
) -> Audit:
    """Judge one routing decision against evidence (ADR 0004): was the chosen model capable, and given measured quality
    on this task type, was a cheaper model just as good (overkill) or a better one clearly available (underpowered)?"""
    chosen = policy.model_by_id(span.get("model"))
    task = span.get("task_type")
    if chosen is None or not task:
        return Audit("unknown", "model or task unknown")
    profile = span.get("profile") if isinstance(span.get("profile"), dict) else None
    if not _capable(chosen, profile):
        return Audit("wrong_capability", f"{chosen.id} lacks a capability the request needed")
    mine = golden.get((task, chosen.id))
    if mine is None or not mine.sufficient or mine.mean is None:
        return Audit("unknown", "not enough golden data for the chosen model")
    pool = [m for m in policy.available_models() if _capable(m, profile)]
    means: dict[str, float] = {}
    for m in pool:
        c = golden.get((task, m.id))
        if c is not None and c.sufficient and c.mean is not None:
            means[m.id] = c.mean
    in_tok = (profile or {}).get("context_tokens") or span.get("prompt_tokens") or 200
    out_tok = (profile or {}).get("expected_output_tokens") or span.get("completion_tokens") or 200

    def cost(m: ModelSpec) -> float:
        return list_cost(m, in_tok, out_tok)

    best_id = max(means, key=lambda k: means[k], default=chosen.id)
    cheaper = [m for m in pool if m.id in means and cost(m) < cost(chosen) and means[m.id] >= mine.mean - QUALITY_TOLERANCE]
    if cheaper:
        alt = min(cheaper, key=cost)
        return Audit("overkill", f"{alt.id} is cheaper and within {QUALITY_TOLERANCE:.2f} quality of {chosen.id}")
    if means and mine.mean < means[best_id] - 3 * QUALITY_TOLERANCE:
        return Audit("underpowered", f"{best_id} scores {means[best_id]:.2f} vs {mine.mean:.2f} on {task}")
    return Audit("ok", "")


# ---- cost regret -----------------------------------------------------------------------------------------------

def cost_regret(
    policy: Policy,
    traffic: Iterable[Mapping[str, Any]],
    golden: Mapping[tuple[str, str], Cell],
) -> dict[str, Any]:
    """Shadow-cost regret per (task type, model): what was spent minus what the cheapest model that met the quality
    bar would have cost for the same tokens. Needs sufficient golden data for both; otherwise `regret` is None.

    `traffic` rows: task_type, model, n, prompt_tokens, completion_tokens, shadow_cost_usd (sums over the window)."""
    rows: list[dict[str, Any]] = []
    by_task: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for t in traffic:
        by_task[t["task_type"] or "(none)"].append(t)
    total_spent = total_regret = 0.0
    for task, items in sorted(by_task.items()):
        cells = {m.id: golden.get((task, m.id)) for m in policy.models}
        usable = {mid: c for mid, c in cells.items() if c is not None and c.sufficient and c.mean is not None}
        best = max((c.mean for c in usable.values() if c.mean is not None), default=None)
        for t in items:
            spent = float(t["shadow_cost_usd"] or 0.0)
            n = int(t["n"])
            row: dict[str, Any] = {"task_type": task, "model": t["model"], "calls": n, "spent_usd": spent,
                                   "quality": None, "alternative": None, "regret_usd": None}
            total_spent += spent
            mine = usable.get(t["model"] or "")
            spec = policy.model_by_id(t["model"])
            if best is not None and mine is not None and mine.mean is not None and spec is not None and n:
                row["quality"] = mine.mean
                bar = best - QUALITY_TOLERANCE
                in_avg = (t["prompt_tokens"] or 0) / n
                out_avg = (t["completion_tokens"] or 0) / n
                ok_models = [policy.model_by_id(mid) for mid, c in usable.items() if (c.mean or 0) >= bar]
                alts = [m for m in ok_models if m is not None]
                if alts:
                    alt = min(alts, key=lambda m: list_cost(m, in_avg, out_avg))
                    would = list_cost(alt, in_avg, out_avg) * n
                    row["alternative"] = alt.id
                    row["regret_usd"] = max(0.0, spent - would)
                    total_regret += row["regret_usd"]
            rows.append(row)
    return {"rows": rows, "total_spent_usd": total_spent, "total_regret_usd": total_regret}
