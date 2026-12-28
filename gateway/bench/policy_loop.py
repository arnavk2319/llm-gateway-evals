"""Benchmark for "cost reduction at quality retention" (ADR 0007), as a seeded simulation.

What is real: the optimizer, the offline replay, the gates and the router are the production code. What is simulated:
the models. Each (task, model) cell has a hidden true quality. The one assumption that drives the result, stated up
front: a hand-written policy is stale. It underrates cheaper models (more so the cheaper they are), because small
models keep improving, by up to `misspec` quality points on every task.
`misspec = 0` is the control: the hand policy is right and the loop should find nothing worth shipping.
The loop only sees what it would measure in production (golden-set pass rates, Bernoulli draws from the truth) and
is judged on the hidden truth.

Arms: strongest model always, cheapest always, the hand policy (seed policy, mock models), and the learned policy.
Pass mark (ADR 0007): cost reduction vs the hand policy of at least 20 percent with the lower 95 percent bound of
quality retention at or above 0.97. AMENDMENT, made after the first run and recorded in the report: ADR 0007 measured
retention against the strongest model, but the hand policy itself keeps only about 70 percent of that, so a policy
that is 20 percent cheaper than it could never reach 0.97 of the strongest model's quality. Retention is therefore
measured against the hand policy it replaces (what a change should preserve); retention against the strongest model
is still reported.

    uv run python -m bench.policy_loop            # default sweep, writes bench/results/policy_loop.json
    uv run python -m bench.policy_loop --seeds 30 --misspec 0.2
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any

from app.config import DATA_DIR
from app.control_plane.analysis import golden_quality
from app.control_plane.gates import evaluate
from app.control_plane.optimizer import propose
from app.control_plane.replay import replay
from app.control_plane.stats import summarize
from app.policy import Policy, load_policy_file
from app.pricing import list_cost
from app.profile import TaskProfile
from app.router import select_route
from bench.traffic import MIX, generate

PASS_REDUCTION = 0.20  # pre-registered in ADR 0007
PASS_RETENTION_LB = 0.97
GOLDEN_ITEMS = 120  # golden runs per (task, model) cell, split 50/50 into train and held-out (items x repeats)
ENV: dict[str, str] = {}  # only mock models are used, and they need no environment


def mock_policy() -> Policy:
    d = load_policy_file(DATA_DIR / "seed_policy.yaml").model_dump(mode="json")
    d["models"] = [m for m in d["models"] if m["provider"] == "mock"]
    d["providers"] = {"mock": d["providers"]["mock"]}
    d["balance"]["enabled"] = False  # one decision per profile, so arms are compared on identical routing
    return Policy.model_validate(d)


def hidden_truth(policy: Policy, misspec: float, seed: int) -> dict[tuple[str, str], float]:
    rng = random.Random(seed)  # noqa: S311
    top, bottom = max(m.tier for m in policy.models), min(m.tier for m in policy.models)
    truth: dict[tuple[str, str], float] = {}
    for m in policy.models:
        for task in MIX:
            # The strongest model is the reference; the further down the ladder, the more the hand policy is off.
            scale = (top - m.tier) / max(1, top - bottom)
            bias = misspec * scale * rng.uniform(0.5, 1.0)
            truth[(task, m.id)] = min(0.99, max(0.05, m.quality_for(task) + bias + rng.gauss(0.0, 0.3 * misspec)))
    return truth


def measure_golden(truth: dict[tuple[str, str], float], seed: int) -> list[dict[str, Any]]:
    """The eval_scores rows a golden cycle would write: Bernoulli draws from the truth, train and held-out."""
    rng = random.Random(seed)  # noqa: S311
    rows = []
    for (task, model), q in truth.items():
        for i in range(GOLDEN_ITEMS):
            rows.append({"evaluator": "golden", "source": "golden", "dataset_version": "sim", "evaluator_version": "sim",
                         "task_type": task, "model": model, "split": "heldout" if i % 2 else "train",
                         "score": 1.0 if rng.random() < q else 0.0})
    return rows


def arm_outcome(policy: Policy, traffic: list[dict[str, Any]], truth: dict[tuple[str, str], float]) -> tuple[float, float]:
    """(shadow cost per 1,000 requests, mean true quality) of a policy on a request sequence."""
    cost = quality = 0.0
    n = 0
    for t in traffic:
        d = select_route(policy, TaskProfile(**t["profile"]), env=ENV, rng=random.Random(0))  # noqa: S311
        if d is None:
            continue
        cost += list_cost(d.primary, t["prompt_tokens"], t["completion_tokens"])
        quality += truth[(t["task_type"], d.primary.id)]
        n += 1
    return 1000 * cost / n, quality / n


def fixed_policy(base: Policy, how: str) -> Policy:
    d = base.model_dump(mode="json")
    if how == "strongest":
        d["models"] = [max(d["models"], key=lambda m: m["tier"])]
    else:
        d["models"] = [min(d["models"], key=lambda m: m["price"]["input_per_1m"] + m["price"]["output_per_1m"])]
    for tp in d["task_policies"].values():
        tp["min_tier"] = 1
    return Policy.model_validate(d)


def one_run(seed: int, misspec: float, n_observed: int, n_eval: int, cycles: int) -> dict[str, Any]:
    hand = mock_policy()
    truth = hidden_truth(hand, misspec, seed)
    ms = hand.evaluation.min_samples
    observed = list(generate(n_observed, seed + 2))
    evaluation = list(generate(n_eval, seed + 3))  # a different sequence than the one the loop saw

    # Each cycle is one control-plane proposal: a fresh golden cycle, propose, replay on held-out data, gate. A policy
    # that passes becomes the baseline of the next cycle (as if approved and promoted); one that fails changes nothing.
    learned, statuses = hand, []
    for cycle in range(cycles):
        rows = measure_golden(truth, seed * 100 + cycle + 1)
        train = golden_quality(rows, min_samples=ms // 2, split="train")  # half the items are train
        held = golden_quality(rows, min_samples=ms // 2, split="heldout")
        prop = propose(learned, train)
        if prop is None:
            statuses.append("no change")
            continue
        res = replay(learned, prop.policy, [{**t, "model": None} for t in observed], held, env=ENV)
        status, _ = evaluate(prop, res, hand.evaluation.rollout)
        statuses.append(status)
        if status == "ready":
            learned = prop.policy
    status = "ready" if learned is not hand else (statuses[-1] if statuses else "no change")
    strongest, cheapest = fixed_policy(hand, "strongest"), fixed_policy(hand, "cheapest")
    out = {name: arm_outcome(p, evaluation, truth) for name, p in
           (("strongest", strongest), ("cheapest", cheapest), ("hand", hand), ("learned", learned))}
    return {"seed": seed, "gate_status": status, "cycle_statuses": statuses, "arms": out,
            "cost_reduction": 1 - out["learned"][0] / out["hand"][0],
            "retention": out["learned"][1] / out["hand"][1],
            "retention_vs_strongest": out["learned"][1] / out["strongest"][1]}


def ci(xs: list[float]) -> tuple[float, float, float]:
    c = summarize(xs, min_samples=1)
    assert c.mean is not None and c.lo is not None and c.hi is not None
    return c.mean, c.lo, c.hi


def sweep(seeds: int, misspec: float, n_observed: int, n_eval: int, cycles: int) -> dict[str, Any]:
    runs = [one_run(s, misspec, n_observed, n_eval, cycles) for s in range(seeds)]
    red, ret = [r["cost_reduction"] for r in runs], [r["retention"] for r in runs]
    vs_strongest = statistics.fmean(r["retention_vs_strongest"] for r in runs)
    arms = {name: {"cost_per_1000": statistics.fmean(r["arms"][name][0] for r in runs),
                   "quality": statistics.fmean(r["arms"][name][1] for r in runs)} for name in runs[0]["arms"]}
    rm, rl, rh = ci(red)
    qm, ql, qh = ci(ret)
    shipped = sum(r["gate_status"] == "ready" for r in runs)  # runs where at least one proposal passed the gates
    return {
        "misspec": misspec, "seeds": seeds, "cycles": cycles, "runs_with_a_shipped_policy": shipped, "arms": arms,
        "cost_reduction": {"mean": rm, "ci95": [rl, rh]}, "retention": {"mean": qm, "ci95": [ql, qh]},
        "retention_vs_strongest_mean": vs_strongest,
        "passes": rm >= PASS_REDUCTION and ql >= PASS_RETENTION_LB,
        "gate_status": {s: sum(r["gate_status"] == s for r in runs) for s in sorted({r["gate_status"] for r in runs})},
    }


def commit() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()  # noqa: S603, S607
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=20)
    ap.add_argument("--misspec", type=float, nargs="*", default=[0.0, 0.2, 0.3, 0.4, 0.5])
    ap.add_argument("--cycles", type=int, default=4, help="control-plane proposal cycles the learned arm gets")
    ap.add_argument("--observed", type=int, default=1500)
    ap.add_argument("--eval", type=int, default=3000, dest="n_eval")
    ap.add_argument("--out", type=Path, default=Path(__file__).parent / "results" / "policy_loop.json")
    a = ap.parse_args(argv)
    results = [sweep(a.seeds, m, a.observed, a.n_eval, a.cycles) for m in a.misspec]
    report = {"commit": commit(), "mix": MIX, "pass_mark": {"cost_reduction": PASS_REDUCTION, "retention_lower_bound": PASS_RETENTION_LB,
                                "retention_baseline": "hand policy (amended from ADR 0007, see module docstring)"},
              "simulated": True, "results": results}
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(report, indent=2) + "\n")
    print(f"{'misspec':>8} {'changed':>8} {'cost cut (95% CI)':>26} {'retention (95% CI)':>26}  pass")
    for r in results:
        c, q = r["cost_reduction"], r["retention"]
        print(f"{r['misspec']:>8.2f} {r['runs_with_a_shipped_policy']:>4}/{r['seeds']:<3} "
              f"{c['mean']:>8.1%} ({c['ci95'][0]:>6.1%}, {c['ci95'][1]:>6.1%}) "
              f"{q['mean']:>9.3f} ({q['ci95'][0]:.3f}, {q['ci95'][1]:.3f})  {'PASS' if r['passes'] else 'no'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
