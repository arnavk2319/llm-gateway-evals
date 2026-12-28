"""Staged rollout of a policy (ADR 0006): shadow, canary steps, promote, roll back.

`decide` is a pure function of the stage, the limits and the evidence, so the same code runs in the control plane and
in the benchmark simulation. Insufficient evidence always means "hold": a rollout never advances, promotes or declares
success on thin data, and it rolls back only on a measured breach.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from ..policy import RolloutConfig

MIN_GUARD_SAMPLES = 30  # canary requests before the error and latency guards may trigger a rollback


@dataclass
class Evidence:
    """What was measured since the current stage began."""

    hours: float
    canary_n: int = 0
    control_n: int = 0
    canary_error_rate: float | None = None
    control_error_rate: float | None = None
    canary_p95_ms: float | None = None
    control_p95_ms: float | None = None
    canary_quality: float | None = None  # mean validator score, when enough scored requests exist
    control_quality: float | None = None
    quality_n: int = 0
    gates_status: str | None = None  # shadow stage: fresh replay result ('ready' | 'rejected' | 'needs_data')
    shadow_n: int = 0
    cost_ratio: float | None = None  # canary cost per request vs control on the same task mix (report only)


@dataclass
class Decision:
    action: str  # hold | to_canary | next_step | ready_to_promote | promote | rollback
    reason: str
    share: float | None = None
    breaches: list[str] = field(default_factory=list)


def breaches(e: Evidence, cfg: RolloutConfig) -> list[str]:
    out: list[str] = []
    if e.canary_n >= MIN_GUARD_SAMPLES and e.control_n >= MIN_GUARD_SAMPLES:
        if e.canary_error_rate is not None and e.control_error_rate is not None \
                and e.canary_error_rate - e.control_error_rate > cfg.max_error_rate_increase:
            out.append(f"error rate {e.canary_error_rate:.1%} vs {e.control_error_rate:.1%}")
        if e.canary_p95_ms and e.control_p95_ms and e.canary_p95_ms > cfg.max_latency_ratio * e.control_p95_ms:
            out.append(f"p95 latency {e.canary_p95_ms:.0f} ms vs {e.control_p95_ms:.0f} ms")
    if e.quality_n >= MIN_GUARD_SAMPLES and e.canary_quality is not None and e.control_quality is not None \
            and e.control_quality - e.canary_quality > cfg.max_quality_drop:
        out.append(f"quality {e.canary_quality:.2f} vs {e.control_quality:.2f}")
    return out


def decide(stage: str, step: int, cfg: RolloutConfig, e: Evidence) -> Decision:
    steps = sorted(min(s, 0.25) for s in cfg.canary_steps) or [0.05]
    if stage == "shadow":
        if e.gates_status == "rejected":
            return Decision("rollback", "the gates no longer pass on fresh traffic")
        if e.shadow_n < cfg.shadow_min_requests or e.hours < cfg.shadow_min_hours:
            return Decision("hold", f"shadow: {e.shadow_n}/{cfg.shadow_min_requests} requests, {e.hours:.1f}/{cfg.shadow_min_hours:.1f} h")
        if e.gates_status != "ready":
            return Decision("hold", "shadow: not enough held-out evidence yet")
        return Decision("to_canary", f"shadow evidence is sufficient; canary at {steps[0]:.0%}", share=steps[0])
    if stage == "canary":
        bad = breaches(e, cfg)
        if bad:
            return Decision("rollback", "guard breached: " + "; ".join(bad), breaches=bad)
        if e.canary_n < cfg.canary_min_requests or e.hours < cfg.canary_min_hours:
            return Decision("hold", f"canary: {e.canary_n}/{cfg.canary_min_requests} requests, {e.hours:.1f}/{cfg.canary_min_hours:.1f} h")
        if step + 1 < len(steps):
            return Decision("next_step", f"clean at {steps[step]:.0%}; widening to {steps[step + 1]:.0%}", share=steps[step + 1])
        return Decision("promote" if cfg.auto_promote else "ready_to_promote",
                        "clean at the final step" + ("" if cfg.auto_promote else "; waiting for approval"))
    return Decision("hold", f"nothing to do in stage {stage}")


def compare_mix(canary: Mapping[str, tuple[int, float]], control: Mapping[str, tuple[int, float]]) -> float | None:
    """Mix-adjusted cost ratio: what the canary requests cost vs what the same task mix cost under the control policy.
    Each map is task -> (requests, mean cost per request). None when the two share no task."""
    shared = [t for t in canary if t in control and canary[t][0] and control[t][0]]
    if not shared:
        return None
    actual = sum(canary[t][0] * canary[t][1] for t in shared)
    expected = sum(canary[t][0] * control[t][1] for t in shared)
    return actual / expected if expected > 0 else None
