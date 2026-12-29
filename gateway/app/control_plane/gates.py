"""Gates a proposal must pass before a person is asked to approve it (ADR 0005). Pure and explicit: each gate says
what it checked, so the dashboard can show why a proposal was held back."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..policy import RolloutConfig
from .optimizer import Proposal
from .replay import ReplayResult
from .shadowcalls import ShadowCallReport


@dataclass
class Gate:
    name: str
    passed: bool | None  # None: cannot tell yet (not enough data)
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


def evaluate(proposal: Proposal, r: ReplayResult, cfg: RolloutConfig, shadow: ShadowCallReport | None = None) -> tuple[str, list[Gate]]:
    """('ready' | 'rejected' | 'needs_data', gates). Anything undecidable is needs_data, never an implicit pass."""
    gates: list[Gate] = []

    def add(name: str, ok: bool | None, detail: str) -> None:
        gates.append(Gate(name, ok, detail))

    add("enough_traffic", r.n >= cfg.min_replay_requests, f"{r.n} replayed requests, need {cfg.min_replay_requests}")
    add("held_out_data", not r.insufficient,
        "all cells have held-out data" if not r.insufficient else "too little held-out data for " + ", ".join(r.insufficient[:6]))
    if r.savings is None or r.retention is None:
        add("saves_cost", None, "no replayed request had held-out data for both policies")
        add("keeps_quality", None, "no replayed request had held-out data for both policies")
    else:
        add("saves_cost", r.savings >= cfg.min_savings, f"saves {r.savings:.1%}, need at least {cfg.min_savings:.1%}")
        add("keeps_quality", r.retention >= cfg.min_retention, f"retains {r.retention:.1%} of quality, need at least {cfg.min_retention:.1%}")
        worst = max(((t, v["baseline_quality"] - v["candidate_quality"]) for t, v in r.per_task.items()), key=lambda x: x[1], default=None)
        if worst is not None:
            add("no_task_regression", worst[1] <= cfg.max_task_regression,
                f"largest per-task loss {worst[1]:.3f} on {worst[0]}, limit {cfg.max_task_regression:.3f}")
    if shadow is not None and shadow.delta_ci is not None and shadow.scored >= cfg.shadow_calls_min:
        add("shadow_calls_ok", shadow.delta_ci[0] >= -cfg.max_task_regression,
            f"{shadow.scored} real calls: quality change {shadow.delta:+.3f} (95% {shadow.delta_ci[0]:+.3f} to {shadow.delta_ci[1]:+.3f}), "
            f"lower bound must stay above -{cfg.max_task_regression:.3f}")
    add("bounded_change", r.changed_share <= cfg.max_changed_share,
        f"{r.changed_share:.0%} of requests routed differently, limit {cfg.max_changed_share:.0%}")
    add("small_steps", all(c.kind != "quality" or abs(c.new - (c.old or 0)) <= cfg.max_quality_step + 1e-9 for c in proposal.changes),
        "every quality prior moved within the step limit")

    data_gates = {"enough_traffic", "held_out_data"}
    if any(g.passed is False and g.name not in data_gates for g in gates):
        return "rejected", gates  # a real problem with the proposal
    if any(g.passed is not True for g in gates):
        return "needs_data", gates  # the proposal may be fine; there is not enough evidence yet
    return "ready", gates
