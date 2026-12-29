"""Shadow calls (ADR 0005, estimator 3): sampling, scoring against the original reply, and the gate they feed."""

from types import SimpleNamespace

from test_cp_loop import mock_policy_dict

from app.control_plane.gates import evaluate
from app.control_plane.optimizer import Proposal
from app.control_plane.replay import ReplayResult
from app.control_plane.shadowcalls import ShadowCallReport, changed_decisions, run_shadow_calls, stratified
from app.control_plane.stats import Cell
from app.policy import Policy, RolloutConfig

BASE = Policy.model_validate(mock_policy_dict())
CAND_D = mock_policy_dict()
CAND_D["task_policies"]["classification"] = {"min_tier": 1}  # cheaper floor: classification now goes to mock/small
CAND = Policy.model_validate(CAND_D)
PROFILE = {"task_type": "classification", "complexity": "low", "context_tokens": 100, "expected_output_tokens": 20}


def row(i, task="classification", model="mock/large", validator=1.0, user="x"):
    return {"span_id": f"s{i}", "profile": {**PROFILE, "task_type": task}, "task_type": task, "model": model,
            "messages": [{"role": "user", "content": "classify this"}], "reply": "ok", "scores": {"validator": validator}}


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    async def shadow_candidates(self, *, days, limit):
        return self.rows


class FakeClient:
    """Answers every call with a fixed reply; counts calls."""

    def __init__(self, text="positive", ok=True):
        self.text, self.ok, self.calls = text, ok, []

    async def call(self, policy, spec, messages, **kw):
        self.calls.append((spec.id, kw["role"]))
        return SimpleNamespace(outcome=SimpleNamespace(ok=self.ok), text=self.text, tool_calls=None)


def test_sampling_is_stratified_by_task_and_bounded():
    rows = [row(i, "classification") for i in range(30)] + [row(100 + i, "code") for i in range(3)]
    picked = stratified(rows, 8)
    assert len(picked) == 8
    assert sum(r["task_type"] == "code" for r in picked) == 3  # the small stratum is fully used, not crowded out


def test_only_decisions_the_candidate_would_change_are_sampled():
    rows = [row(1, model="mock/large"), row(2, model="mock/small")]
    ch = changed_decisions(BASE, CAND, rows, env={})
    assert [r["span_id"] for r in ch] == ["s1"] and ch[0]["candidate_model"] == "mock/small"


async def test_shadow_calls_compare_the_new_reply_with_the_original_and_check_the_model_based_estimate():
    rows = [row(i) for i in range(10)]
    client = FakeClient("positive")
    held = {("classification", "mock/large"): Cell(40, 0.94, 0.9, 0.97, True), ("classification", "mock/small"): Cell(40, 0.9, 0.85, 0.95, True)}
    rep = await run_shadow_calls(store=FakeStore(rows), client=client, baseline=BASE, candidate=CAND, heldout=held,
                                 budget=6, run_id="t", env={})
    assert rep.sampled == 6 and rep.scored == 6 and rep.candidates == 10
    assert all(c == ("mock/small", "shadow_call") or c[1] == "quality_judge" for c in client.calls)
    assert rep.delta is not None and abs(rep.delta) < 1e-9  # a valid reply scores like the original (1.0 vs 1.0)
    assert rep.model_based_delta is not None and abs(rep.model_based_delta - (0.9 - 0.94)) < 1e-9


async def test_a_worse_reply_shows_up_as_a_negative_delta_and_a_failing_gate():
    rows = [{**row(i, validator=1.0), "profile": {**PROFILE, "needs_json": True}} for i in range(12)]
    cfg = RolloutConfig(shadow_calls_min=8)
    rep = await run_shadow_calls(store=FakeStore(rows), client=FakeClient("this is not json"), baseline=BASE, candidate=CAND, heldout={},
                                 budget=12, run_id="t", env={})  # invalid JSON fails the JSON validator
    assert rep.scored == 12 and rep.delta is not None and rep.delta < -0.05
    status, gates = evaluate(Proposal(policy=CAND, changes=[]), ReplayResult(n=100, savings=0.3, retention=1.0, changed=10), cfg, rep)
    by = {g.name: g for g in gates}
    assert by["shadow_calls_ok"].passed is False and status == "rejected"


async def test_failed_calls_and_missing_scores_are_skipped_not_counted():
    rows = [row(1), {**row(2), "scores": {}}, row(3)]
    rep = await run_shadow_calls(store=FakeStore(rows), client=FakeClient(ok=False), baseline=BASE, candidate=CAND,
                                 heldout={}, budget=10, run_id="t", env={})
    assert rep.sampled == 3 and rep.scored == 0 and rep.skipped == 3 and rep.delta is None


async def test_too_few_shadow_calls_do_not_become_a_gate_and_zero_budget_calls_nothing():
    client = FakeClient("positive")
    rep = await run_shadow_calls(store=FakeStore([row(1)]), client=client, baseline=BASE, candidate=CAND, heldout={}, budget=0,
                                 run_id="t", env={})
    assert rep.sampled == 0 and client.calls == []
    few = ShadowCallReport(sampled=3, scored=3, delta=-0.5, delta_ci=(-0.6, -0.4))
    _, gates = evaluate(Proposal(policy=CAND, changes=[]), ReplayResult(n=100, savings=0.3, retention=1.0, changed=10), RolloutConfig(), few)
    assert "shadow_calls_ok" not in {g.name for g in gates}


# ---- on Postgres: the candidate query and the proposal flow --------------------------------------------------

import json  # noqa: E402
import os  # noqa: E402

import pytest  # noqa: E402
from test_cp_loop import GOOD, seed_golden, seed_traffic, world  # noqa: E402,F401  (world is a fixture)

pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


async def add_content(sink, n):
    """Captured content and a validator score for the n newest external spans."""
    async with sink.pool.connection() as conn:
        cur = await conn.execute("SELECT span_id FROM spans WHERE origin = 'external' ORDER BY created_at DESC LIMIT %s", (n,))
        ids = [r[0] for r in await cur.fetchall()]
        for sid in ids:
            await conn.execute(
                "INSERT INTO span_content (span_id, expires_at, messages, reply) VALUES (%s, now() + interval '1 day', %s, 'ok')",
                (sid, json.dumps([{"role": "user", "content": "classify this"}])))
            await conn.execute(
                "INSERT INTO eval_scores (span_id, evaluator, evaluator_version, score, verdict, source) "
                "VALUES (%s, 'validator', 'v1', 1.0, 'pass', 'traffic')", (sid,))
    return ids


@pg
async def test_the_candidate_query_returns_content_with_the_original_scores(world):  # noqa: F811
    sink, store, loop, *_ = world
    await seed_traffic(sink, 6, 0)
    ids = await add_content(sink, 4)
    rows = await store.shadow_candidates(days=7, limit=50)
    assert {r["span_id"] for r in rows} == set(ids)
    assert all(r["scores"] == {"validator": 1.0} and r["messages"][0]["role"] == "user" for r in rows)


@pg
async def test_a_proposal_records_its_shadow_call_report_and_passes_the_gate(world):  # noqa: F811
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    await add_content(sink, 60)
    loop.client = FakeClient("positive")
    out = await loop.propose(force=True)
    item = (await store.get_state("proposals"))["items"][0]
    assert out["result"] == "ready" and item["shadow_calls"]["scored"] >= 8
    assert any(g["name"] == "shadow_calls_ok" and g["passed"] for g in item["gates"])
    row = await loop.registry.get(out["version"])
    assert row["evalSummary"]["proposal"]["shadow_calls"]["scored"] >= 8
