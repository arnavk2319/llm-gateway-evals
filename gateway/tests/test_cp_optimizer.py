import pytest

from app.config import DATA_DIR
from app.control_plane.gates import evaluate
from app.control_plane.optimizer import propose, protected_equal
from app.control_plane.replay import profile_of, replay
from app.control_plane.stats import Cell
from app.policy import Policy, load_policy_file

BASE = load_policy_file(DATA_DIR / "seed_policy.yaml")
MOCK = [m for m in BASE.models if m.provider == "mock"]


def cell(mean, n=60):
    return Cell(n, mean, max(0.0, mean - 0.05), min(1.0, mean + 0.05), n >= 30)


def mock_only() -> Policy:
    d = BASE.model_dump()
    d["models"] = [m for m in d["models"] if m["provider"] == "mock"]
    d["providers"] = {"mock": d["providers"]["mock"]}
    return Policy.model_validate(d)


MOCK_POLICY = mock_only()
# The small model is as good as the large one on classification, much worse on code.
GOLDEN = {
    ("classification", "mock/small"): cell(0.92), ("classification", "mock/medium"): cell(0.93), ("classification", "mock/large"): cell(0.94),
    ("code", "mock/small"): cell(0.30), ("code", "mock/medium"): cell(0.60), ("code", "mock/large"): cell(0.90),
}


def traffic(task, n, model="mock/large", prompt=500, completion=300):
    return [{"profile": {"task_type": task, "complexity": "medium", "context_tokens": prompt, "expected_output_tokens": completion},
             "task_type": task, "model": model, "prompt_tokens": prompt, "completion_tokens": completion} for _ in range(n)]


def test_the_optimizer_moves_priors_toward_measurement_within_the_step_limit():
    p = propose(MOCK_POLICY, GOLDEN)
    assert p is not None
    for ch in p.changes:
        if ch.kind == "quality":
            assert abs(ch.new - ch.old) <= MOCK_POLICY.evaluation.rollout.max_quality_step + 1e-9
    cand = {m.id: m for m in p.policy.models}
    assert cand["mock/small"].quality_for("code") < MOCK_POLICY.model_by_id("mock/small").quality_for("code") + 1e-9


def test_it_never_changes_providers_safety_weights_or_its_own_limits():
    p = propose(MOCK_POLICY, GOLDEN)
    assert p is not None and protected_equal(MOCK_POLICY, p.policy)
    p.policy.safety.enabled = False
    assert not protected_equal(MOCK_POLICY, p.policy)
    p.policy.safety.enabled = True
    p.policy.evaluation.rollout.min_retention = 0.0
    assert not protected_equal(MOCK_POLICY, p.policy)


def test_it_lowers_a_tier_floor_only_where_a_cheaper_tier_is_measurably_as_good_and_never_raises_one():
    d = MOCK_POLICY.model_dump()
    d["task_policies"]["classification"] = {"min_tier": 3}
    d["task_policies"]["code"] = {"min_tier": 1}
    pol = Policy.model_validate(d)
    p = propose(pol, GOLDEN)
    assert p is not None
    floors = {c.target: (c.old, c.new) for c in p.changes if c.kind == "min_tier"}
    assert floors["classification"] == (3, 2)  # one step at a time
    assert "code" not in floors  # small is clearly worse on code, but raising a floor is not this optimizer's job
    assert p.policy.task_policy("code").min_tier == 1


def test_a_noisy_measurement_that_the_prior_already_explains_changes_nothing():
    # prior 0.72 for medium; 40 items at 0.75 is entirely consistent with it
    cells = {("review", "mock/medium"): cell(0.75, n=40)}
    assert propose(MOCK_POLICY, cells) is None
    # a perfect score on few items is not certainty either: 20/20 is compatible with a 0.88 prior
    assert propose(MOCK_POLICY, {("review", "mock/large"): cell(1.0, n=20)}) is None


def test_no_data_or_thin_data_proposes_nothing():
    assert propose(MOCK_POLICY, {}) is None
    thin = {k: cell(c.mean, n=5) for k, c in GOLDEN.items()}
    assert propose(MOCK_POLICY, thin) is None


def test_it_is_deterministic():
    a, b = propose(MOCK_POLICY, GOLDEN), propose(MOCK_POLICY, GOLDEN)
    assert a is not None and b is not None
    assert a.policy.model_dump() == b.policy.model_dump() and [c.to_dict() for c in a.changes] == [c.to_dict() for c in b.changes]


def cheaper_policy():
    """A baseline that sends classification to the large model and a candidate that is free to use a cheaper one."""
    d = MOCK_POLICY.model_dump()
    d["task_policies"]["classification"] = {"min_tier": 3}
    d["balance"]["enabled"] = False
    base = Policy.model_validate(d)
    d2 = base.model_dump()
    d2["task_policies"]["classification"] = {"min_tier": 1}
    return base, Policy.model_validate(d2)


def test_replay_prices_both_policies_on_the_same_traffic():
    base, cand = cheaper_policy()
    res = replay(base, cand, traffic("classification", 80), GOLDEN)
    assert res.n == 80 and res.changed == 80 and res.unroutable == 0
    assert res.savings is not None and res.savings > 0.5
    assert res.retention is not None and res.retention > 0.97
    assert res.savings_ci[0] <= res.savings <= res.savings_ci[1] and not res.insufficient
    assert res.per_task["classification"]["candidate_cost"] < res.per_task["classification"]["baseline_cost"]


def test_missing_held_out_data_is_reported_not_guessed():
    base, cand = cheaper_policy()
    res = replay(base, cand, traffic("classification", 80), {("classification", "mock/large"): cell(0.94)})
    assert "classification/mock/small" in res.insufficient or "classification/mock/medium" in res.insufficient
    assert res.savings is None and res.retention is None


def test_the_gates_pass_a_good_proposal_and_say_why_they_hold_back_a_bad_one():
    base, cand = cheaper_policy()
    prop = propose(base, GOLDEN)
    assert prop is not None
    cfg = base.evaluation.rollout
    mix = traffic("classification", 80) + traffic("code", 80)  # only classification routes differently
    good = replay(base, cand, mix, GOLDEN)
    status, gates = evaluate(prop, good, cfg)
    assert status == "ready", [g.to_dict() for g in gates]

    bad_golden = {**GOLDEN, ("classification", "mock/small"): cell(0.30), ("classification", "mock/medium"): cell(0.30)}
    worse = replay(base, cand, mix, bad_golden)
    status, gates = evaluate(prop, worse, cfg)
    assert status == "rejected" and {g.name for g in gates if g.passed is False} >= {"keeps_quality"}

    few = replay(base, cand, traffic("classification", 5) + traffic("code", 5), GOLDEN)
    status, gates = evaluate(prop, few, cfg)
    assert status == "needs_data" and next(g for g in gates if g.name == "enough_traffic").passed is False


def test_a_proposal_that_changes_too_much_is_rejected():
    base, cand = cheaper_policy()
    prop = propose(base, GOLDEN)
    cfg = base.evaluation.rollout.model_copy(update={"max_changed_share": 0.5})
    res = replay(base, cand, traffic("classification", 80) + traffic("code", 40), GOLDEN)  # 67% change
    status, gates = evaluate(prop, res, cfg)
    assert status == "rejected" and next(g for g in gates if g.name == "bounded_change").passed is False


def test_profiles_round_trip_from_stored_json():
    p = profile_of({"task_type": "code", "needs_tools": True, "context_tokens": 7, "junk": 1}, None)
    assert p.task_type == "code" and p.needs_tools and p.context_tokens == 7
    assert profile_of(None, "chat").task_type == "chat"


@pytest.mark.parametrize("n", [0])
def test_empty_traffic_gives_an_empty_result(n):
    base, cand = cheaper_policy()
    res = replay(base, cand, [], GOLDEN)
    assert res.n == 0 and res.savings is None and res.changed_share == 0
