"""The policy loop end to end on Postgres: propose, gate, approve, shadow, canary, promote, roll back (ADR 0005, 0006)."""

import contextlib
import json
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from conftest import chat, make_gateway, settle

from app.config import DATA_DIR
from app.control_plane.loop import PolicyLoop
from app.control_plane.rollout import Evidence, compare_mix, decide
from app.control_plane.store import ControlPlaneStore
from app.graph.nodes import canary_bucket
from app.policy import MAX_CANARY_SHARE, Policy, PolicyStore, RolloutConfig, load_policy_file
from app.sinks import PostgresSink

CFG = RolloutConfig(shadow_min_requests=10, shadow_min_hours=0.0, canary_min_requests=40, canary_min_hours=0.0,
                    canary_steps=[0.05, 0.25])


# ---- pure rollout decisions -----------------------------------------------------------------------------

def ev(**kw):
    return Evidence(**{"hours": 5.0, **kw})


def test_shadow_waits_for_enough_evidence_then_starts_the_canary():
    assert decide("shadow", 0, CFG, ev(shadow_n=3, gates_status="ready")).action == "hold"
    assert decide("shadow", 0, CFG, ev(shadow_n=50, gates_status="needs_data")).action == "hold"
    d = decide("shadow", 0, CFG, ev(shadow_n=50, gates_status="ready"))
    assert d.action == "to_canary" and d.share == 0.05
    assert decide("shadow", 0, CFG, ev(shadow_n=50, gates_status="rejected")).action == "rollback"


def test_a_canary_widens_only_after_enough_clean_traffic_and_then_waits_for_a_person():
    thin = ev(canary_n=10, control_n=200, canary_error_rate=0.0, control_error_rate=0.0)
    assert decide("canary", 0, CFG, thin).action == "hold"  # thin data never advances
    clean = ev(canary_n=60, control_n=500, canary_error_rate=0.01, control_error_rate=0.01)
    d = decide("canary", 0, CFG, clean)
    assert d.action == "next_step" and d.share == 0.25
    assert decide("canary", 1, CFG, clean).action == "ready_to_promote"
    assert decide("canary", 1, CFG.model_copy(update={"auto_promote": True}), clean).action == "promote"


@pytest.mark.parametrize("bad", [
    {"canary_error_rate": 0.10, "control_error_rate": 0.01},
    {"canary_p95_ms": 3000.0, "control_p95_ms": 1000.0},
    {"canary_quality": 0.6, "control_quality": 0.9, "quality_n": 100},
])
def test_a_measured_breach_rolls_back_even_before_the_minimum_traffic(bad):
    base = {"canary_n": 35, "control_n": 300, "canary_error_rate": 0.0, "control_error_rate": 0.0}
    d = decide("canary", 0, CFG, ev(**{**base, **bad}))
    assert d.action == "rollback" and d.breaches


def test_guards_do_not_fire_on_a_handful_of_requests():
    d = decide("canary", 0, CFG, ev(canary_n=5, control_n=300, canary_error_rate=1.0, control_error_rate=0.0))
    assert d.action == "hold"


def test_the_mix_adjusted_cost_ratio_ignores_a_different_task_mix():
    canary = {"code": (10, 1.0), "chat": (90, 0.1)}
    control = {"code": (100, 2.0), "chat": (100, 0.2)}
    assert compare_mix(canary, control) == pytest.approx((10 * 1.0 + 90 * 0.1) / (10 * 2.0 + 90 * 0.2))
    assert compare_mix({"x": (1, 1.0)}, control) is None


def test_the_canary_bucket_is_stable_and_spread_out():
    assert canary_bucket("run_a") == canary_bucket("run_a")
    xs = [canary_bucket(f"run_{i}") for i in range(2000)]
    assert all(0 <= x < 1 for x in xs)
    assert 0.03 < sum(x < 0.05 for x in xs) / len(xs) < 0.07


# ---- Postgres ---------------------------------------------------------------------------------------------

pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")
DSN = os.environ.get("TEST_DATABASE_URL", "")
MODELS = ["mock/small", "mock/medium", "mock/large"]


def mock_policy_dict() -> dict:
    pol = load_policy_file(DATA_DIR / "seed_policy.yaml")
    d = pol.model_dump(mode="json")
    d["models"] = [m for m in d["models"] if m["provider"] == "mock"]
    d["providers"] = {"mock": d["providers"]["mock"]}
    d["task_policies"]["classification"] = {"min_tier": 3}  # expensive on purpose: the loop should find a cheaper way
    for m in d["models"]:  # priors that already match what the golden set will measure, so only the tier floor moves
        for (task, model), q in GOOD.items():
            if m["id"] == model:
                m["quality"][task] = q
    d["balance"]["enabled"] = False
    d["evaluation"]["rollout"] = CFG.model_dump()
    return d


@pytest.fixture
async def world():
    sink = PostgresSink(DSN)
    await sink.open(migrate=True)
    async with sink.pool.connection() as conn:
        for t in ("control_plane_state", "control_plane_runs", "eval_scores", "span_content", "spans", "runs"):
            await conn.execute(f"DELETE FROM {t}")
        await conn.execute("DELETE FROM routing_policy")
    base = Policy.model_validate(mock_policy_dict())
    version = await sink.save_policy(base.model_dump(mode="json"), status="active", created_by="test")
    ps = PolicyStore(DATA_DIR / "seed_policy.yaml", 0.0, sink)  # ttl 0: always re-read
    await ps.startup()
    store = ControlPlaneStore(sink.pool)
    clock = {"now": datetime.now(UTC)}
    loop = PolicyLoop(store, sink, ps, clock=lambda: clock["now"])
    yield sink, store, loop, ps, clock, version
    with contextlib.suppress(Exception):  # a gateway built on this sink closes it
        await sink.close()


async def seed_golden(sink, quality):
    """quality: {(task, model): pass rate}. 40 train and 40 held-out items per cell."""
    async with sink.pool.connection() as conn:
        for (task, model), q in quality.items():
            for split in ("train", "heldout"):
                for i in range(40):
                    sid = f"g_{task}_{model}_{split}_{i}".replace("/", "_")
                    await conn.execute(
                        "INSERT INTO runs (run_id) VALUES (%s) ON CONFLICT DO NOTHING", (f"cp-golden-{sid}",))
                    await conn.execute(
                        "INSERT INTO spans (span_id, run_id, status, origin, model) VALUES (%s,%s,'ok','internal',%s) "
                        "ON CONFLICT DO NOTHING", (sid, f"cp-golden-{sid}", model))
                    await conn.execute(
                        """INSERT INTO eval_scores (span_id, evaluator, evaluator_version, score, verdict, task_type, model,
                                                    source, item_id, dataset_version, split)
                           VALUES (%s,'golden','dv1',%s,'x',%s,%s,'golden',%s,'dv1',%s) ON CONFLICT DO NOTHING""",
                        (sid, 1.0 if i < round(q * 40) else 0.0, task, model, sid, split))


async def seed_traffic(sink, n_class, n_code, when=None, served="active", version=None, error_rate=0.0, model="mock/large"):
    when = when or datetime.now(UTC)
    async with sink.pool.connection() as conn:
        for i in range(n_class + n_code):
            task = "classification" if i < n_class else "code"
            rid = f"run_{uuid.uuid4().hex[:10]}"
            await conn.execute("INSERT INTO runs (run_id) VALUES (%s)", (rid,))
            failed = error_rate and (i % round(1 / error_rate) == 0)
            await conn.execute(
                """INSERT INTO spans (span_id, run_id, status, origin, task_type, model, profile, prompt_tokens, completion_tokens,
                                      shadow_cost_usd, latency_ms, policy_version, policy_status_served, created_at)
                   VALUES (%s,%s,%s,'external',%s,%s,%s,300,100,0.001,200,%s,%s,%s)""",
                (f"call_{uuid.uuid4().hex[:12]}", rid, "error" if failed else "ok", task, model,
                 json.dumps({"task_type": task, "complexity": "medium", "context_tokens": 300, "expected_output_tokens": 100}),
                 version, served, when))


GOOD = {("classification", "mock/small"): 0.9, ("classification", "mock/medium"): 0.92, ("classification", "mock/large"): 0.94,
        ("code", "mock/small"): 0.3, ("code", "mock/medium"): 0.88, ("code", "mock/large"): 0.9}


@pg
async def test_without_golden_data_nothing_is_proposed(world):
    sink, store, loop, *_ = world
    await seed_traffic(sink, 40, 40)
    assert (await loop.propose(force=True))["result"] == "no change supported by the data"


@pg
async def test_a_good_proposal_becomes_a_draft_waiting_for_approval(world):
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    out = await loop.propose(force=True)
    gates = (await store.get_state("proposals"))["items"][0]["gates"]
    assert out["result"] == "ready" and out["version"], (out, [g for g in gates if not g["passed"]])
    row = await loop.registry.get(out["version"])
    assert row["status"] == "draft" and row["createdBy"] == "control_plane" and row["parentVersion"] == active
    assert row["evalSummary"]["state"] == "awaiting_approval" and row["evalSummary"]["proposal"]["gates"]
    assert (await ps.get(force=True)).version == active  # nothing about serving changed
    again = await loop.propose(force=True)
    assert again["skipped"] == "a proposal is waiting for approval"
    events = (await store.get_state("policy_events"))["events"]
    assert events[-1]["event"] == "proposed"


@pg
async def test_a_proposal_that_loses_quality_is_rejected_and_never_published(world):
    sink, store, loop, *_ = world
    bad = {**GOOD, ("classification", "mock/small"): 0.2, ("classification", "mock/medium"): 0.2}
    await seed_golden(sink, bad)
    await seed_traffic(sink, 60, 60)
    out = await loop.propose(force=True)
    assert out.get("result") in ("no change supported by the data", "rejected"), out
    assert not (await store.get_state("proposals") or {"items": []})["items"] or all(
        p["version"] is None for p in (await store.get_state("proposals"))["items"])
    assert len(await loop.registry.list()) == 1  # only the active version exists


@pg
async def test_the_full_staged_rollout_to_promotion(world):
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    version = (await loop.propose(force=True))["version"]

    assert await loop.approve(version, "tester") == "ok"
    assert (await loop.registry.get(version, False))["status"] == "shadow"
    assert (await ps.canary()) is None  # shadow serves nobody
    assert await loop.approve(version, "tester") != "ok"  # not twice

    clock["now"] += timedelta(hours=1)
    await seed_traffic(sink, 20, 20)  # fresh traffic during shadow
    out = await loop.step()
    assert out["action"] == "to_canary", out
    assert (await loop.registry.get(version, False))["status"] == "canary"
    cand, share = await ps.canary()
    assert cand.version == version and share == 0.05
    assert (await ps.get(force=True)).version == active

    # clean canary traffic at 5%, plus control traffic
    await seed_traffic(sink, 30, 30, served="canary", version=version, model="mock/small", when=clock["now"] + timedelta(seconds=1))
    await seed_traffic(sink, 200, 200, served="active", version=active, when=clock["now"] + timedelta(seconds=1))
    clock["now"] += timedelta(hours=1)
    assert (await loop.step())["action"] == "next_step"
    assert (await ps.canary())[1] == 0.25
    await seed_traffic(sink, 30, 30, served="canary", version=version, model="mock/small", when=clock["now"] + timedelta(seconds=1))
    clock["now"] += timedelta(hours=1)
    assert (await loop.step())["action"] == "ready_to_promote"
    assert (await store.get_state("rollout"))["stage"] == "ready"
    assert (await loop.step())["action"] == "waiting for approval"  # auto_promote is off

    assert await loop.promote(version, "tester") == "ok"
    assert (await ps.get(force=True)).version == version
    assert await ps.canary() is None and await store.get_state("rollout") is None
    assert (await loop.registry.get(active, False))["status"] == "retired"
    kinds = [e["event"] for e in (await store.get_state("policy_events"))["events"]]
    assert kinds == ["proposed", "approved", "to_canary", "next_step", "canary_clean", "promoted"]
    assert (await store.get_state("proposals"))["items"][0]["status"] == "promoted"


@pg
async def test_a_breach_in_the_canary_rolls_back_automatically(world):
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    version = (await loop.propose(force=True))["version"]
    await loop.approve(version, "tester")
    clock["now"] += timedelta(hours=1)
    await seed_traffic(sink, 20, 20)
    assert (await loop.step())["action"] == "to_canary"
    await seed_traffic(sink, 40, 0, served="canary", version=version, error_rate=0.5, model="mock/small", when=clock["now"] + timedelta(seconds=1))
    await seed_traffic(sink, 200, 0, served="active", version=active, when=clock["now"] + timedelta(seconds=1))
    out = await loop.step()
    assert out["action"] == "rollback" and "error rate" in out["reason"]
    assert (await loop.registry.get(version, False))["status"] == "rolled_back"
    assert await ps.canary() is None and await store.get_state("rollout") is None
    assert (await ps.get(force=True)).version == active
    last = (await store.get_state("policy_events"))["events"][-1]
    assert last["event"] == "rolled_back" and "error rate" in last["detail"]
    assert (await store.get_state("proposals"))["items"][0]["status"] == "rolled_back"


@pg
async def test_thin_canary_traffic_holds_and_a_person_can_roll_back_any_time(world):
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    version = (await loop.propose(force=True))["version"]
    await loop.approve(version, "tester")
    clock["now"] += timedelta(hours=1)
    await seed_traffic(sink, 20, 20)
    await loop.step()
    await seed_traffic(sink, 3, 0, served="canary", version=version, model="mock/small", when=clock["now"] + timedelta(seconds=1))
    clock["now"] += timedelta(hours=5)
    assert (await loop.step())["action"] == "hold"
    assert await loop.rollback(version, "tester", "changed my mind") == "ok"
    assert await ps.canary() is None


@pg
async def test_a_person_can_reject_a_proposal(world):
    sink, store, loop, ps, clock, active = world
    await seed_golden(sink, GOOD)
    await seed_traffic(sink, 60, 60)
    version = (await loop.propose(force=True))["version"]
    assert await loop.reject(version, "tester") == "ok"
    assert (await loop.registry.get(version, False))["status"] == "retired"
    assert await loop.approve(version, "tester") != "ok"


# ---- the hot path -----------------------------------------------------------------------------------------

@pg
async def test_canary_requests_are_served_by_the_candidate_and_marked_so(world):
    sink, store, loop, ps, clock, active = world
    d = mock_policy_dict()
    d["task_policies"]["default"] = {"min_tier": 1}
    d["task_policies"]["classification"] = {"min_tier": 1}
    cand = await sink.save_policy(d, status="draft", created_by="test", parent_version=active)
    assert await loop.registry.transition(cand, "canary", allowed_from={"draft"}, summary={"canary_share": 0.25}) == "ok"
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=DSN, policy_ttl_s=0.0) as (c, _):
        seen = {"active": 0, "canary": 0}
        rid_by_group: dict[str, str] = {}
        for i in range(120):
            rid = f"run_t{i}"
            r = await c.post("/v1/chat/completions", json=chat("label this"), headers={"x-run-id": rid})
            assert r.status_code == 200
            expect = "canary" if canary_bucket(rid) < 0.25 else "active"
            seen[expect] += 1
            rid_by_group[rid] = expect
        # sticky: the same run id always lands in the same group
        r1 = await c.post("/v1/chat/completions", json=chat("again"), headers={"x-run-id": "run_t3"})
        await settle()
        assert 10 < seen["canary"] < 55
        async with sink.pool.connection() as conn:
            cur = await conn.execute("SELECT run_id, policy_status_served, policy_version FROM spans WHERE run_id LIKE 'run_t%' AND origin = 'external'")
            rows = await cur.fetchall()
        assert rows and all(r[1] == rid_by_group[r[0]] for r in rows)
        assert all((r[2] == cand) == (r[1] == "canary") for r in rows)
        assert r1.status_code == 200


@pg
async def test_the_kill_switch_pinned_requests_and_the_share_ceiling(world):
    sink, store, loop, ps, clock, active = world
    cand = await sink.save_policy(mock_policy_dict(), status="draft", created_by="test", parent_version=active)
    await loop.registry.transition(cand, "canary", allowed_from={"draft"}, summary={"canary_share": 1.0})
    assert (await ps.canary())[1] == MAX_CANARY_SHARE  # a stored 100% is capped
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=DSN, policy_ttl_s=0.0, disable_canary=True) as (c, _):
        for i in range(20):
            await c.post("/v1/chat/completions", json=chat("hi"), headers={"x-run-id": f"run_k{i}"})
        await settle()
        async with sink.pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM spans WHERE run_id LIKE 'run_k%' AND policy_status_served = 'canary'")
            assert (await cur.fetchone())[0] == 0
    sink2 = PostgresSink(DSN)  # the first gateway closed the sink it was given
    await sink2.open(migrate=True)
    sink = sink2
    async with make_gateway(sink_obj=sink2, sink="postgres", database_url=DSN, policy_ttl_s=0.0) as (c, _):
        for i in range(20):
            await c.post("/v1/chat/completions", json={**chat("hi"), "model": "mock/small"}, headers={"x-run-id": f"run_p{i}"})
        await settle()
        async with sink.pool.connection() as conn:
            cur = await conn.execute("SELECT count(*) FROM spans WHERE run_id LIKE 'run_p%' AND policy_status_served = 'canary'")
            assert (await cur.fetchone())[0] == 0  # pinned requests never take part
