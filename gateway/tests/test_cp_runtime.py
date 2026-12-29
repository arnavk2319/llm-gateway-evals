"""Control plane runtime against a real Postgres (skipped without TEST_DATABASE_URL)."""

import asyncio
import os
import uuid

import pytest
from conftest import chat, make_gateway

from app.control_plane.graph import CPContext
from app.control_plane.runtime import ControlPlane
from app.control_plane.store import EPOCH, ControlPlaneStore
from app.sinks import PostgresSink

pytestmark = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")

TOKEN = "t" * 40


@pytest.fixture
async def sink():
    s = PostgresSink(os.environ["TEST_DATABASE_URL"])
    await s.open(migrate=True)
    async with s.pool.connection() as conn:
        await conn.execute("DELETE FROM control_plane_state; DELETE FROM control_plane_runs; DELETE FROM spans; DELETE FROM runs;")
    yield s
    await s.close()


async def seed(n=3):
    """Make n real requests through a gateway of their own (it closes its pool when done)."""
    dsn = os.environ["TEST_DATABASE_URL"]
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    run = "run_cp_" + uuid.uuid4().hex[:8]
    async with make_gateway(sink_obj=own, sink="postgres", database_url=dsn) as (c, _):
        for i in range(n):
            r = await c.post("/v1/chat/completions", json=chat(f"hello {i}"), headers={"x-run-id": run})
            assert r.status_code == 200
        await asyncio.sleep(0.2)


def plane(sink, **kw):
    return ControlPlane(CPContext(store=ControlPlaneStore(sink.pool), settle_s=0.0, **kw))


async def test_a_tick_reads_the_window_summarizes_it_and_moves_the_watermark(sink):
    await seed(4)
    cp = plane(sink)
    res = await cp.tick("manual")
    assert res.status == "completed" and res.run_id
    runs = await cp.store.recent_runs()
    r = runs[0]
    assert r["status"] == "completed" and r["nodes_done"] == ["collect_window", "enrich", "commit"]
    assert r["stats"]["collected"] == 4 and r["stats"]["cells"][0]["n"] >= 1
    assert r["stats"]["watermark_advanced"] is True
    again = await cp.tick("manual")  # nothing new: the window is empty, the watermark stays
    assert again.status == "completed"
    assert (await cp.store.recent_runs())[0]["stats"]["collected"] == 0


async def test_only_one_tick_runs_at_a_time(sink):
    cp1, cp2 = plane(sink), plane(sink)
    assert await cp1.store.acquire_lease(cp1.holder, 60)
    busy = await cp2.start("cron")
    assert busy.status == "busy" and busy.run_id is None
    await cp1.store.release_lease(cp1.holder)
    ok = await cp2.tick("cron")
    assert ok.status == "completed"
    assert await cp2.store.lease_holder() is None  # released at the end


async def test_an_expired_lease_can_be_taken_over(sink):
    cp = plane(sink)
    assert await cp.store.acquire_lease("dead-instance", -1)  # already expired
    assert (await cp.tick("cron")).status == "completed"


async def test_running_out_of_time_stops_at_a_node_and_does_not_move_the_watermark(sink):
    await seed(3)
    t = {"now": 0.0}

    def clock():
        t["now"] += 1.0  # every check costs a second
        return t["now"]

    cp = plane(sink, budget_s=2.5, clock=clock)
    res = await cp.tick("manual")
    assert res.status == "partial"
    wm_at, wm_id = await cp.store.get_watermark()
    assert wm_id == ""  # commit never ran, so the same window is read again next time
    nxt = await plane(sink).tick("manual")
    assert nxt.status == "completed" and (await cp.store.recent_runs())[0]["stats"]["collected"] == 3


async def test_a_failing_node_marks_the_run_failed_and_releases_the_lease(sink):
    async def boom(state):
        raise RuntimeError("judge exploded")

    cp = ControlPlane(CPContext(store=ControlPlaneStore(sink.pool), settle_s=0.0), extra_nodes=[("boom", boom)])
    res = await cp.tick("manual")
    assert res.status == "failed"
    run = (await cp.store.recent_runs())[0]
    assert run["status"] == "failed" and "boom" in run["error"] and "commit" not in run["nodes_done"]
    assert await cp.store.lease_holder() is None


async def test_the_watermark_only_moves_forward(sink):
    from datetime import UTC, datetime, timedelta

    store = ControlPlaneStore(sink.pool)
    t = datetime.now(UTC)
    await store.set_watermark(t, "b")
    await store.set_watermark(t - timedelta(hours=1), "z")
    assert (await store.get_watermark())[1] == "b"
    await store.set_watermark(t, "c")
    assert (await store.get_watermark())[1] == "c"


async def test_scores_are_idempotent(sink):
    await seed(1)
    store = ControlPlaneStore(sink.pool)
    span = (await store.spans_after(EPOCH, "", 5))[0]["span_id"]
    row = {"span_id": span, "evaluator": "validator", "evaluator_version": "v1", "score": 1.0, "task_type": "chat", "model": "m"}
    assert await store.write_scores([row]) == 1
    assert await store.write_scores([row]) == 0
    assert await store.scored_span_ids("validator", "v1", [span]) == {span}


# ---- the HTTP trigger ---------------------------------------------------------------------------------

async def test_the_routes_need_the_token_and_do_not_exist_without_one(sink):
    dsn = os.environ["TEST_DATABASE_URL"]
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, control_plane_token=TOKEN) as (c, _):
        assert (await c.post("/internal/control-plane/tick")).status_code == 401
        assert (await c.post("/internal/control-plane/tick", headers={"authorization": "Bearer nope"})).status_code == 401
        ok = await c.post("/internal/control-plane/tick?wait=true", headers={"authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200 and ok.json()["status"] == "completed"
        st = await c.get("/internal/control-plane/status", headers={"authorization": f"Bearer {TOKEN}"})
        assert st.status_code == 200 and st.json()["runs"][0]["status"] == "completed"
        assert st.json()["stale"] is False and st.json()["last_success_at"]
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, control_plane_token="short") as (c, _):
        assert (await c.post("/internal/control-plane/tick")).status_code == 404  # too short a token: not mounted
    async with make_gateway() as (c, _):
        assert (await c.post("/internal/control-plane/tick")).status_code == 404


async def test_a_gateway_without_postgres_answers_503(monkeypatch):
    async with make_gateway(control_plane_token=TOKEN) as (c, _):
        r = await c.post("/internal/control-plane/tick", headers={"authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 503


async def test_scores_can_be_read_back_filtered(sink):
    await seed(2)
    store = ControlPlaneStore(sink.pool)
    spans = await store.spans_after(EPOCH, "", 5)
    await store.write_scores([
        {"span_id": spans[0]["span_id"], "evaluator": "validator", "evaluator_version": "v1", "score": 1.0, "source": "traffic"},
        {"span_id": spans[1]["span_id"], "evaluator": "judge:x", "evaluator_version": "r1", "score": 0.5, "source": "golden"},
    ])
    assert len(await store.scores_for()) == 2
    assert [r["evaluator"] for r in await store.scores_for(evaluator_prefix="judge")] == ["judge:x"]
    assert [r["source"] for r in await store.scores_for(source="traffic")] == ["traffic"]
    assert len(await store.scores_for(hours=1)) == 2


async def test_status_is_stale_until_a_run_completes_and_again_when_it_gets_old(sink):
    dsn = os.environ["TEST_DATABASE_URL"]
    async with sink.pool.connection() as conn:
        for t in ("control_plane_runs", "control_plane_state"):
            await conn.execute(f"DELETE FROM {t}")
    auth = {"authorization": f"Bearer {TOKEN}"}
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, control_plane_token=TOKEN) as (c, _):
        st = (await c.get("/internal/control-plane/status", headers=auth)).json()
        assert st["stale"] is True and st["last_success_at"] is None  # nothing has run yet
        assert (await c.post("/internal/control-plane/tick?wait=true", headers=auth)).json()["status"] == "completed"
        assert (await c.get("/internal/control-plane/status", headers=auth)).json()["stale"] is False
        async with sink.pool.connection() as conn:
            await conn.execute("UPDATE control_plane_runs SET finished_at = now() - interval '3 hours'")
        assert (await c.get("/internal/control-plane/status", headers=auth)).json()["stale"] is True
