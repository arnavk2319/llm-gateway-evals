"""offline_replay (ADR 0005): what would a candidate policy have done to real traffic?

It reruns the real router (`select_route`) over recorded request profiles under both policies and prices the two
decisions. Quality comes only from the held-out golden cells (never the data the optimizer tuned on). A decision
whose cell has too little data is reported as `insufficient`, never guessed.
"""

from __future__ import annotations

import os
import random
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..policy import Policy
from ..pricing import list_cost
from ..profile import TaskProfile
from ..router import select_route
from .stats import Cell, bootstrap_ci

CellMap = Mapping[tuple[str, str], Cell]
_PROFILE_FIELDS = set(TaskProfile.__dataclass_fields__)


def profile_of(raw: Mapping[str, Any] | None, task_type: str | None) -> TaskProfile:
    d = {k: v for k, v in (raw or {}).items() if k in _PROFILE_FIELDS}
    if task_type and "task_type" not in d:
        d["task_type"] = task_type
    return TaskProfile(**d)


@dataclass
class ReplayResult:
    n: int = 0
    unroutable: int = 0
    changed: int = 0
    baseline_cost: float = 0.0
    candidate_cost: float = 0.0
    baseline_quality: float | None = None
    candidate_quality: float | None = None
    insufficient: list[str] = field(default_factory=list)  # "task/model" cells without enough held-out data
    savings: float | None = None  # share of baseline cost saved
    savings_ci: tuple[float, float] | None = None
    retention: float | None = None  # candidate quality / baseline quality
    retention_ci: tuple[float, float] | None = None
    per_task: dict[str, dict[str, Any]] = field(default_factory=dict)
    agreement_observed: float | None = None  # share of requests where the candidate picks what really served them

    @property
    def changed_share(self) -> float:
        return self.changed / self.n if self.n else 0.0

    def to_dict(self) -> dict[str, Any]:
        d = {k: getattr(self, k) for k in (
            "n", "unroutable", "changed", "baseline_cost", "candidate_cost", "baseline_quality", "candidate_quality",
            "insufficient", "savings", "retention", "per_task", "agreement_observed")}
        d["changed_share"] = self.changed_share
        d["savings_ci"] = list(self.savings_ci) if self.savings_ci else None
        d["retention_ci"] = list(self.retention_ci) if self.retention_ci else None
        return d


def replay(
    baseline: Policy,
    candidate: Policy,
    traffic: Sequence[Mapping[str, Any]],
    heldout: CellMap,
    *,
    env: Mapping[str, str] | None = None,
    seed: int = 0,
) -> ReplayResult:
    """`traffic` rows: profile (dict), task_type, model (what actually served it), prompt_tokens, completion_tokens."""
    env = dict(os.environ) if env is None else env
    res = ReplayResult()
    rows: list[tuple[float, float, float, float]] = []  # base cost, cand cost, base quality, cand quality
    by_task: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    insufficient: set[str] = set()
    agree = 0
    for t in traffic:
        prof = profile_of(t.get("profile"), t.get("task_type"))
        rng_a, rng_b = random.Random(seed), random.Random(seed)  # noqa: S311 (reproducible spreading, not security)
        a = select_route(baseline, prof, env=env, rng=rng_a)
        b = select_route(candidate, prof, env=env, rng=rng_b)
        if a is None or b is None:
            res.unroutable += 1
            continue
        res.n += 1
        if t.get("model") == b.primary.id:
            agree += 1
        if a.primary.id != b.primary.id:
            res.changed += 1
        in_tok = t.get("prompt_tokens") or prof.context_tokens
        out_tok = t.get("completion_tokens") or prof.expected_output_tokens
        qa = heldout.get((prof.task_type, a.primary.id))
        qb = heldout.get((prof.task_type, b.primary.id))
        usable = True
        for key, c in (((prof.task_type, a.primary.id), qa), ((prof.task_type, b.primary.id), qb)):
            if c is None or not c.sufficient or c.mean is None:
                insufficient.add(f"{key[0]}/{key[1]}")
                usable = False
        ca, cb = list_cost(a.primary, in_tok, out_tok), list_cost(b.primary, in_tok, out_tok)
        res.baseline_cost += ca
        res.candidate_cost += cb
        if usable and qa is not None and qb is not None and qa.mean is not None and qb.mean is not None:
            row = (ca, cb, qa.mean, qb.mean)
            rows.append(row)
            by_task[prof.task_type].append(row)
    res.insufficient = sorted(insufficient)
    res.agreement_observed = agree / res.n if res.n else None
    if rows:
        bc = sum(r[0] for r in rows)
        cc = sum(r[1] for r in rows)
        res.baseline_quality = sum(r[2] for r in rows) / len(rows)
        res.candidate_quality = sum(r[3] for r in rows) / len(rows)
        res.savings = (bc - cc) / bc if bc > 0 else 0.0
        res.retention = res.candidate_quality / res.baseline_quality if res.baseline_quality else None
        res.savings_ci, res.retention_ci = _bootstrap(rows, seed)
        for task, rs in sorted(by_task.items()):
            res.per_task[task] = {
                "n": len(rs),
                "baseline_quality": sum(r[2] for r in rs) / len(rs),
                "candidate_quality": sum(r[3] for r in rs) / len(rs),
                "baseline_cost": sum(r[0] for r in rs),
                "candidate_cost": sum(r[1] for r in rs),
            }
    return res


def _bootstrap(rows: Sequence[tuple[float, float, float, float]], seed: int, n_boot: int = 300) -> tuple[tuple[float, float], tuple[float, float]]:
    rng = random.Random(seed)  # noqa: S311
    n = len(rows)
    sav: list[float] = []
    ret: list[float] = []
    for _ in range(n_boot):
        s = [rows[rng.randrange(n)] for _ in range(n)]
        bc, cc = sum(r[0] for r in s), sum(r[1] for r in s)
        bq, cq = sum(r[2] for r in s), sum(r[3] for r in s)
        sav.append((bc - cc) / bc if bc > 0 else 0.0)
        ret.append(cq / bq if bq else 1.0)
    sav.sort()
    ret.sort()
    lo, hi = int(0.025 * n_boot), int(0.975 * n_boot) - 1
    return (sav[lo], sav[hi]), (ret[lo], ret[hi])


def heldout_cells(rows: Sequence[Mapping[str, Any]], *, min_samples: int, version: str | None = None) -> dict[tuple[str, str], Cell]:
    """Golden pass rates on the held-out split of the newest (or named) dataset version."""
    from .analysis import golden_quality

    return golden_quality(rows, min_samples=min_samples, split="heldout", version=version)


__all__ = ["ReplayResult", "bootstrap_ci", "heldout_cells", "profile_of", "replay"]
