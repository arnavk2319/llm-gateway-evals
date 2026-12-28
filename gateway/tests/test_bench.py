"""The benchmark harness is code too: it must be deterministic and must not invent a win (ADR 0007)."""

from collections import Counter

from bench.policy_loop import mock_policy, one_run, sweep
from bench.traffic import MIX, generate, to_chat


def test_the_synthetic_workload_is_reproducible_and_matches_its_published_mix():
    a, b = list(generate(3000, seed=7)), list(generate(3000, seed=7))
    assert a == b and a != list(generate(3000, seed=8))
    shares = Counter(r["task_type"] for r in a)
    for task, share in MIX.items():
        assert abs(shares[task] / 3000 - share) < 0.03, task
    assert all(r["profile"]["needs_tools"] == (r["task_type"] == "agent_tool") for r in a)
    assert to_chat(a[0])["messages"][0]["content"].startswith("[")


def test_when_the_hand_policy_is_right_the_loop_changes_nothing():
    for seed in range(4):
        r = one_run(seed, misspec=0.0, n_observed=400, n_eval=400, cycles=2)
        assert r["gate_status"] != "ready" and r["cost_reduction"] == 0 and r["retention"] == 1, r


def test_a_shipped_policy_never_buys_savings_with_quality():
    shipped = 0
    for seed in range(6):
        r = one_run(seed, misspec=0.5, n_observed=600, n_eval=600, cycles=3)
        if r["gate_status"] == "ready":
            shipped += 1
            assert r["cost_reduction"] > 0 and r["retention"] >= 0.99, r
    assert shipped >= 1  # with a stale hand policy the loop should find something


def test_a_sweep_reports_intervals_and_the_pass_mark():
    s = sweep(seeds=3, misspec=0.4, n_observed=300, n_eval=300, cycles=2)
    assert {"cost_reduction", "retention", "passes", "arms", "runs_with_a_shipped_policy"} <= set(s)
    lo, hi = s["cost_reduction"]["ci95"]
    assert lo <= s["cost_reduction"]["mean"] <= hi
    assert s["arms"]["strongest"]["quality"] >= s["arms"]["cheapest"]["quality"]
    assert s["arms"]["strongest"]["cost_per_1000"] >= s["arms"]["hand"]["cost_per_1000"] >= s["arms"]["cheapest"]["cost_per_1000"]
    assert mock_policy().models
