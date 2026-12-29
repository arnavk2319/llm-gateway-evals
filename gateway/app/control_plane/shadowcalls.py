"""The third replay estimator (ADR 0005): real shadow calls on a sample of changed decisions.

For requests that opted-in users allowed us to keep, where the candidate policy would pick a different model than the
one that served them, call the candidate's model with the same (redacted) prompt as an internal call, score the reply
with the same evaluators that scored the original, and compare. This is the only unbiased estimate of quality change;
it is small (a budget per proposal, stratified by task) and reported next to the model-based estimate it checks.
"""

from __future__ import annotations

import logging
import os
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..checks import run_checks, score
from ..policy import Policy
from ..router import select_route
from .judge import RUBRIC_VERSION, judge_messages, normalize, parse_verdict, pick_judge
from .replay import CellMap, profile_of
from .stats import bootstrap_ci

log = logging.getLogger("gateway.control_plane")


@dataclass
class ShadowCallReport:
    sampled: int = 0
    scored: int = 0
    skipped: int = 0  # throttled, failed or unscorable
    candidates: int = 0  # changed decisions with captured content that could have been sampled
    delta: float | None = None  # mean (candidate reply score - original reply score)
    delta_ci: tuple[float, float] | None = None
    model_based_delta: float | None = None  # what the golden cells predicted for the same pairs
    agrees: bool | None = None  # does the model-based estimate fall inside the interval?
    per_task: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in ("sampled", "scored", "skipped", "candidates", "delta", "model_based_delta", "agrees", "per_task")}
        d["delta_ci"] = list(self.delta_ci) if self.delta_ci else None
        return d


def stratified(rows: Sequence[Mapping[str, Any]], budget: int, seed: int = 0) -> list[Mapping[str, Any]]:
    """Round-robin over task types so no single task uses the whole budget."""
    rng = random.Random(seed)  # noqa: S311 (sampling, not security)
    by_task: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for r in rows:
        by_task[r.get("task_type") or "unknown"].append(r)
    for v in by_task.values():
        rng.shuffle(v)
    out: list[Mapping[str, Any]] = []
    tasks = sorted(by_task)
    while len(out) < budget and any(by_task[t] for t in tasks):
        for t in tasks:
            if by_task[t] and len(out) < budget:
                out.append(by_task[t].pop())
    return out


def changed_decisions(baseline: Policy, candidate: Policy, rows: Sequence[Mapping[str, Any]], env: Mapping[str, str] | None = None) -> list[Mapping[str, Any]]:
    """Captured requests where the candidate would pick a model other than the one that really served them."""
    env = dict(os.environ) if env is None else env
    out: list[Mapping[str, Any]] = []
    for r in rows:
        prof = profile_of(r.get("profile"), r.get("task_type"))
        b = select_route(candidate, prof, env=env, rng=random.Random(0))  # noqa: S311
        if b is not None and b.primary.id != r.get("model"):
            out.append({**r, "candidate_model": b.primary.id})
    return out


async def run_shadow_calls(
    *, store: Any, client: Any, baseline: Policy, candidate: Policy, heldout: CellMap, budget: int, run_id: str,
    lookback_days: int = 7, env: Mapping[str, str] | None = None, seed: int = 0,
) -> ShadowCallReport:
    rep = ShadowCallReport()
    if budget <= 0:
        return rep
    rows = await store.shadow_candidates(days=lookback_days, limit=500)
    todo = changed_decisions(baseline, candidate, rows, env)
    rep.candidates = len(todo)
    deltas: list[float] = []
    model_deltas: list[float] = []
    by_task: dict[str, list[float]] = defaultdict(list)
    for r in stratified(todo, budget, seed):
        rep.sampled += 1
        spec = candidate.model_by_id(r["candidate_model"])
        orig = r.get("scores") or {}
        if spec is None or "validator" not in orig:
            rep.skipped += 1
            continue
        res = await client.call(candidate, spec, r["messages"], role="shadow_call", task_type=r.get("task_type"),
                                run_id=run_id, parent_span_id=r["span_id"])
        if res.outcome is None or not res.outcome.ok:
            rep.skipped += 1
            continue
        needs_json = bool((r.get("profile") or {}).get("needs_json"))
        new_val = score(run_checks(res.text, res.tool_calls or [], candidate.quality_checks, needs_json=needs_json))
        d = new_val - float(orig["validator"])
        judge = pick_judge(candidate, env, judged=spec.id, user_content=True)
        if judge is not None and f"judge:{judge.id}" in orig:  # same evaluator as the original reply had
            jr = await client.call(candidate, judge, judge_messages(r.get("task_type"), r["messages"], res.text, res.tool_calls or []),
                                   role="quality_judge", task_type=r.get("task_type"), run_id=run_id, parent_span_id=r["span_id"])
            verdict = parse_verdict(jr.text) if jr.outcome is not None and jr.outcome.ok else None
            if verdict is not None:
                d = (d + (normalize(verdict[0]) - float(orig[f"judge:{judge.id}"]))) / 2  # average the two evaluators
        deltas.append(d)
        by_task[r.get("task_type") or "unknown"].append(d)
        rep.scored += 1
        qa = heldout.get((r.get("task_type") or "", r.get("model") or ""))
        qb = heldout.get((r.get("task_type") or "", r["candidate_model"]))
        if qa and qb and qa.sufficient and qb.sufficient and qa.mean is not None and qb.mean is not None:
            model_deltas.append(qb.mean - qa.mean)
    if deltas:
        m, lo, hi = bootstrap_ci(deltas, seed=seed)
        rep.delta, rep.delta_ci = m, (lo, hi)
        for t, xs in sorted(by_task.items()):
            rep.per_task[t] = {"n": len(xs), "delta": sum(xs) / len(xs)}
    if model_deltas:
        rep.model_based_delta = sum(model_deltas) / len(model_deltas)
        if rep.delta_ci:
            rep.agrees = rep.delta_ci[0] - 1e-9 <= rep.model_based_delta <= rep.delta_ci[1] + 1e-9
    return rep


__all__ = ["RUBRIC_VERSION", "ShadowCallReport", "changed_decisions", "run_shadow_calls", "stratified"]
