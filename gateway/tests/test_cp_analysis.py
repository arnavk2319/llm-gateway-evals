import json
import os

import pytest
from conftest import chat, make_gateway, settle

from app.config import DATA_DIR
from app.control_plane.analysis import audit_decision, cost_regret, golden_quality, quality_cells
from app.control_plane.stats import Cell
from app.policy import Policy, load_policy_file

POLICY = load_policy_file(DATA_DIR / "seed_policy.yaml")


def cell(mean, n=40):
    return Cell(n, mean, mean - 0.05, mean + 0.05, n >= 30)


def span(model, task="chat", **kw):
    return {"model": model, "task_type": task, "profile": {"context_tokens": 300, "expected_output_tokens": 200}, **kw}


def mock_ids():
    return [m.id for m in POLICY.available_models({}) if m.provider == "mock"]


def test_quality_cells_keep_evaluators_and_versions_apart():
    rows = [
        {"task_type": "chat", "model": "m", "evaluator": "golden", "evaluator_version": "d1", "score": 1.0, "split": "train"},
        {"task_type": "chat", "model": "m", "evaluator": "golden", "evaluator_version": "d1", "score": 0.0, "split": "heldout"},
        {"task_type": "chat", "model": "m", "evaluator": "golden", "evaluator_version": "d2", "score": 1.0, "split": "train"},
        {"task_type": "chat", "model": "m", "evaluator": "judge:x", "evaluator_version": "r1", "score": 0.5, "split": None},
        {"task_type": None, "model": "m", "evaluator": "golden", "evaluator_version": "d1", "score": 1.0, "split": None},
    ]
    cells = quality_cells(rows, min_samples=2)
    assert set(cells) == {("chat", "m", "golden", "d1"), ("chat", "m", "golden", "d2"), ("chat", "m", "judge:x", "r1")}
    assert cells[("chat", "m", "golden", "d1")].n == 2 and cells[("chat", "m", "golden", "d1")].sufficient
    assert not cells[("chat", "m", "golden", "d2")].sufficient
    held = quality_cells(rows, min_samples=1, split="heldout")
    assert list(held) == [("chat", "m", "golden", "d1")] and held[("chat", "m", "golden", "d1")].mean == 0.0


def test_golden_quality_uses_the_newest_dataset_version_only():
    rows = [
        {"task_type": "chat", "model": "m", "evaluator": "golden", "source": "golden", "dataset_version": "a", "evaluator_version": "a", "score": 0.0, "split": "train"},
        {"task_type": "chat", "model": "m", "evaluator": "golden", "source": "golden", "dataset_version": "b", "evaluator_version": "b", "score": 1.0, "split": "train"},
    ]
    assert golden_quality(rows, min_samples=1, version="a")[("chat", "m")].mean == 0.0
    assert golden_quality(rows, min_samples=1, version="b")[("chat", "m")].mean == 1.0


def test_a_decision_is_overkill_when_a_cheaper_model_is_as_good():
    big, small = "mock/large", "mock/small"
    golden = {("chat", big): cell(0.90), ("chat", small): cell(0.88)}
    a = audit_decision(POLICY, span(big), golden)
    assert a.verdict == "overkill" and small in a.detail and a.score == 0.0


def test_a_decision_is_ok_when_the_quality_gap_justifies_the_price():
    golden = {("chat", "mock/large"): cell(0.90), ("chat", "mock/small"): cell(0.60), ("chat", "mock/medium"): cell(0.75)}
    assert audit_decision(POLICY, span("mock/large"), golden).verdict == "ok"


def test_a_decision_is_underpowered_when_a_much_better_model_exists():
    golden = {("chat", "mock/small"): cell(0.40), ("chat", "mock/large"): cell(0.90)}
    a = audit_decision(POLICY, span("mock/small"), golden)
    assert a.verdict == "underpowered" and "mock/large" in a.detail


def test_a_missing_capability_is_flagged_without_needing_data():
    d = POLICY.model_dump()
    for m in d["models"]:
        if m["id"] == "mock/small":
            m["capabilities"]["tools"] = False
    weak = Policy.model_validate(d)
    s = span("mock/small", task="agent_tool", profile={"needs_tools": True})
    assert audit_decision(weak, s, {}).verdict == "wrong_capability"


def test_thin_data_gives_no_verdict_rather_than_a_guess():
    a = audit_decision(POLICY, span("mock/large"), {("chat", "mock/large"): cell(0.9, n=5)})
    assert a.verdict == "unknown" and a.score is None
    assert audit_decision(POLICY, {"model": "nope", "task_type": "chat"}, {}).verdict == "unknown"


def test_regret_is_the_spend_above_the_cheapest_model_that_met_the_bar():
    golden = {("chat", "mock/large"): cell(0.90), ("chat", "mock/small"): cell(0.88), ("chat", "mock/medium"): cell(0.5)}
    traffic = [{"task_type": "chat", "model": "mock/large", "n": 100, "prompt_tokens": 100_000.0,
                "completion_tokens": 50_000.0, "shadow_cost_usd": 10.0}]
    out = cost_regret(POLICY, traffic, golden)
    row = out["rows"][0]
    assert row["alternative"] == "mock/small" and row["quality"] == 0.90
    assert 0 < row["regret_usd"] <= 10.0 and out["total_regret_usd"] == row["regret_usd"]
    assert out["total_spent_usd"] == 10.0


def test_regret_is_unknown_without_enough_golden_data():
    traffic = [{"task_type": "chat", "model": "mock/large", "n": 10, "prompt_tokens": 1000.0, "completion_tokens": 500.0,
                "shadow_cost_usd": 1.0}]
    row = cost_regret(POLICY, traffic, {})["rows"][0]
    assert row["regret_usd"] is None and row["alternative"] is None


# ---- the nodes, on Postgres -------------------------------------------------------------------------------

pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


@pg
async def test_a_tick_audits_decisions_computes_regret_and_watches_its_own_cost(tmp_path):
    from test_cp_eval import GOLDEN, build_plane

    from app.sinks import PostgresSink

    dsn = os.environ["TEST_DATABASE_URL"]
    sink = PostgresSink(dsn)
    await sink.open(migrate=True)
    async with sink.pool.connection() as conn:
        await conn.execute("DELETE FROM control_plane_state; DELETE FROM control_plane_runs; DELETE FROM eval_scores; "
                           "DELETE FROM spans; DELETE FROM runs")
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    async with make_gateway(sink_obj=own, sink="postgres", database_url=dsn) as (c, _):
        for i in range(4):
            assert (await c.post("/v1/chat/completions", json=chat(f"hi {i}"))).status_code == 200
        await settle()
    (tmp_path / "classification.jsonl").write_text("\n".join(json.dumps(r) for r in GOLDEN) + "\n")
    cp, ps, store = build_plane(sink, golden_dir=tmp_path)
    await ps.startup()
    policy_min = (await ps.get()).evaluation.min_samples
    assert policy_min >= 1
    await cp.tick("manual")
    run = (await store.recent_runs())[0]
    assert run["status"] == "completed", run
    assert run["stats"]["golden"]["scored"] > 0
    assert isinstance(run["stats"]["route_audit"], dict)
    reg = await store.get_state("cost_regret")
    assert reg and reg["window_days"] == 7 and "rows" in reg
    mon = await store.get_state("self_monitor")
    assert mon and {r["role"] for r in mon["roles"]} >= {"golden_runner"}
    assert mon["internal_cost_share"] is None or mon["internal_cost_share"] >= 0
    await sink.close()
    await own.close()
