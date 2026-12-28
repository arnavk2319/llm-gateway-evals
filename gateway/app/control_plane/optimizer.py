"""propose_policy (ADR 0005): a deterministic, constrained optimizer.

It changes only two things in a policy: the per-task quality priors of models (moved toward what the golden set
measured) and the per-task tier floor (lowered, never raised, where a cheaper tier is measurably as good).
Providers, safety, retries, weights, evaluation and rollout limits are never touched; `protected_equal` checks that.
No LLM is involved, so the same inputs always give the same proposal.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..policy import Policy, TaskPolicy
from .stats import Cell, wilson

CellMap = Mapping[tuple[str, str], Cell]  # (task_type, model id) -> golden cell (train split)


@dataclass
class Change:
    kind: str  # quality | min_tier
    target: str
    old: float | int | None
    new: float | int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "target": self.target, "old": self.old, "new": self.new, "reason": self.reason}


@dataclass
class Proposal:
    policy: Policy
    changes: list[Change] = field(default_factory=list)


def _usable(c: Cell | None) -> bool:
    return c is not None and c.sufficient and c.mean is not None


def protected_dump(p: Policy) -> dict[str, Any]:
    """Everything the optimizer may not change."""
    d = p.model_dump(mode="json", exclude={"version", "status", "task_policies"})
    for m in d["models"]:
        m.pop("quality", None)
    return d


def protected_equal(a: Policy, b: Policy) -> bool:
    return protected_dump(a) == protected_dump(b)


def propose(
    policy: Policy, golden: CellMap, *, max_step: float | None = None, tolerance: float | None = None
) -> Proposal | None:
    """A candidate policy, or None when the data supports no change."""
    cfg = policy.evaluation.rollout
    step = cfg.max_quality_step if max_step is None else max_step
    tol = cfg.quality_tolerance if tolerance is None else tolerance
    cand = policy.model_copy(deep=True)
    changes: list[Change] = []
    tasks = sorted({t for t, _ in golden})
    avail = {m.id for m in cand.available_models()}

    for task in tasks:
        for m in cand.models:
            c = golden.get((task, m.id))
            if not _usable(c) or m.id not in avail:
                continue
            assert c is not None and c.mean is not None
            lo, hi = wilson(c.mean, c.n)  # golden scores are pass or fail, so a binomial interval is the honest one
            old = m.quality_for(task)
            if lo <= old <= hi:
                continue  # the measurement does not contradict the prior: do not chase noise
            target = max(0.0, min(1.0, lo if old < lo else hi))  # move to the nearest edge of the interval
            new = round(old + max(-step, min(step, target - old)), 4)
            if abs(new - old) >= 0.01:
                m.quality[task] = new
                changes.append(Change("quality", f"{m.id}/{task}", round(old, 4), new,
                                      f"golden train pass rate {c.mean:.2f} ({lo:.2f} to {hi:.2f}) over {c.n} items"))

    # Tier floors only ever go DOWN, one step per proposal, and only where a cheaper tier is measurably as good: the
    # lower bound of the cheaper tier's best model is within tolerance of the best lower bound. Lower bounds on both
    # sides mean a noisy cell can never justify a cheaper tier. Protecting quality is the priors' job (a model whose
    # measured quality is below its prior loses score in routing) and the gates' job (retention, per-task loss).
    by_task: dict[str, list[tuple[int, float]]] = {}
    for task in tasks:
        for m in cand.models:
            c = golden.get((task, m.id))
            if m.id in avail and _usable(c):
                assert c is not None and c.mean is not None
                by_task.setdefault(task, []).append((m.tier, wilson(c.mean, c.n)[0]))
    for task, pts in sorted(by_task.items()):
        tiers = sorted({t for t, _ in pts})
        current = cand.task_policy(task).min_tier
        if len(tiers) < 2 or current <= tiers[0]:
            continue
        best_lo = max(lo for _, lo in pts)
        ok_tiers = [t for t in tiers if max(lo for tt, lo in pts if tt == t) >= best_lo - tol]
        want = min(ok_tiers)
        if want < current:
            new_floor = max(want, current - 1)
            cand.task_policies[task] = TaskPolicy(min_tier=new_floor)
            changes.append(Change("min_tier", task, current, new_floor,
                                  f"tier {want} is within {tol:.2f} of the best measured quality (lower bound {best_lo:.2f})"))

    if not changes:
        return None
    assert protected_equal(policy, cand), "the optimizer changed something it must not"
    return Proposal(cand, changes)
