"""The evaluation read models and the usage-by-key endpoint the dashboard uses (ADR 0001)."""

import os
import uuid

import pytest
from conftest import chat, make_gateway, settle
from test_auth import bearer

from app.auth import generate_key, hash_key
from app.sinks import PostgresSink

TOKEN = "d" * 40
AUTH = {"authorization": f"Bearer {TOKEN}"}
pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


async def test_evaluation_endpoints_need_the_dashboard_token_and_a_database():
    async with make_gateway(dashboard_token=TOKEN) as (c, _):
        assert (await c.get("/dashboard/v1/evaluation/quality")).status_code == 401
        assert (await c.get("/dashboard/v1/evaluation/quality", headers=AUTH)).status_code == 503


@pytest.fixture
async def world():
    dsn = os.environ["TEST_DATABASE_URL"]
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    uid = "usr_" + uuid.uuid4().hex[:12]
    key = generate_key()
    async with own.pool.connection() as conn:
        for t in ("control_plane_state", "control_plane_runs", "eval_scores", "human_labels", "judge_calibration",
                  "span_content", "spans", "runs"):
            await conn.execute(f"DELETE FROM {t}")
        await conn.execute("DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users WHERE email LIKE 'cpd-%')")
        await conn.execute("DELETE FROM users WHERE email LIKE 'cpd-%'")
        await conn.execute("INSERT INTO users (id, email, password_hash, allow_eval_sampling) VALUES (%s,%s,'x',true)",
                           (uid, "cpd-" + uid + "@example.com"))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'primary',%s,%s,%s)",
                           ("key_" + uid[4:], key[:12], hash_key(key), uid))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'idle',%s,%s,%s)",
                           ("key2_" + uid[4:], "gw_idle00000", hash_key(generate_key()), uid))
    async with make_gateway(sink_obj=own, sink="postgres", database_url=dsn, dashboard_token=TOKEN,
                            control_plane_token="c" * 40, cp_settle_s=0.0, capture_content_rate=1.0, auth="required") as (c, _):
        yield c, key, uid


async def run_and_wait(c):
    """Start a run from the dashboard and wait for that run (not an older one) to finish."""
    import asyncio

    before = ((await c.get("/dashboard/v1/evaluation/status", headers=AUTH)).json()["runs"] or [{"id": 0}])[0]["id"]
    assert (await c.post("/dashboard/v1/evaluation/run", headers=AUTH)).status_code == 202
    for _ in range(150):
        st = (await c.get("/dashboard/v1/evaluation/status", headers=AUTH)).json()
        if st["runs"] and st["runs"][0]["id"] > before and st["runs"][0]["status"] != "running":
            return st
        await asyncio.sleep(0.2)
    raise AssertionError("the run did not finish")


@pg
async def test_usage_by_key_includes_unused_keys_and_respects_the_user_scope(world):
    c, key, uid = world
    for i in range(3):
        assert (await c.post("/v1/chat/completions", json=chat(f"q{i}"), headers=bearer(key))).status_code == 200
    await settle()
    resp = await c.get("/dashboard/v1/usage/keys", params={"user": uid}, headers=AUTH)
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    by = {r["name"]: r for r in rows}
    assert by["primary"]["requests"] == 3 and by["primary"]["errors"] == 0 and by["primary"]["tokens"] > 0
    assert by["idle"]["requests"] == 0  # unused keys are listed so they can be revoked
    other = (await c.get("/dashboard/v1/usage/keys", params={"user": "usr_000000000000"}, headers=AUTH)).json()
    assert other == []


@pg
async def test_a_run_from_the_dashboard_fills_the_quality_and_regret_reports(world):
    c, key, _ = world
    for i in range(4):
        await c.post("/v1/chat/completions", json=chat(f"question {i}?"), headers=bearer(key))
    await settle()
    st = await run_and_wait(c)
    assert st["runs"][0]["status"] == "completed", st["runs"][0]
    assert st["selfMonitor"] and "roles" in st["selfMonitor"]
    q = (await c.get("/dashboard/v1/evaluation/quality", headers=AUTH)).json()
    assert q["datasetVersion"] and q["golden"] and q["minSamples"] >= 1
    assert {"all", "heldout", "task", "model"} <= set(q["golden"][0])
    assert any(t["evaluator"].startswith("judge:") for t in q["traffic"])
    assert all(t["trusted"] is False for t in q["traffic"] if t["evaluator"].startswith("judge:"))  # not calibrated yet
    r = (await c.get("/dashboard/v1/evaluation/regret", headers=AUTH)).json()
    assert r["regret"] and "rows" in r["regret"] and isinstance(r["audit"], list)


@pg
async def test_labelling_calibrates_the_judge(world):
    c, key, _ = world
    for i in range(12):
        await c.post("/v1/chat/completions", json=chat(f"label me {i}"), headers=bearer(key))
    await settle()
    await run_and_wait(c)
    queue = (await c.get("/dashboard/v1/evaluation/label-queue", params={"limit": 12}, headers=AUTH)).json()
    assert len(queue) == 12 and queue[0]["messages"] and queue[0]["judge_score"] == pytest.approx(0.75)
    for i, item in enumerate(queue):  # the mock judge always says 4/5: agree on some, disagree on others
        body = {"spanId": item["span_id"], "taskType": item["task_type"] or "chat", "rater": "me", "score": 4 if i % 2 else 2}
        assert (await c.post("/dashboard/v1/evaluation/labels", json=body, headers=AUTH)).status_code == 201
    bad = {"spanId": "nope", "taskType": "chat", "rater": "me", "score": 3}
    assert (await c.post("/dashboard/v1/evaluation/labels", json=bad, headers=AUTH)).status_code == 404
    assert (await c.post("/dashboard/v1/evaluation/labels", json={**bad, "score": 9}, headers=AUTH)).status_code == 422
    assert (await c.get("/dashboard/v1/evaluation/label-queue", headers=AUTH)).json() == []  # all labelled now
    await run_and_wait(c)
    q = (await c.get("/dashboard/v1/evaluation/quality", headers=AUTH)).json()
    cal = q["calibration"]
    assert cal and cal[0]["n"] == 12 and cal[0]["kappa"] is not None


@pg
async def test_the_proposal_endpoints_report_state_and_refuse_bad_decisions(world):
    c, _, _ = world
    r = (await c.get("/dashboard/v1/evaluation/proposals", headers=AUTH)).json()
    assert r == {"proposals": [], "rollout": None, "events": []}
    for action in ("approve", "reject", "promote", "rollback"):
        res = await c.post(f"/dashboard/v1/evaluation/proposals/999/{action}", headers=AUTH)
        assert res.status_code == 409, (action, res.text)  # nothing to act on; never a silent success
    assert (await c.post("/dashboard/v1/evaluation/proposals/1/launch", headers=AUTH)).status_code == 422
    assert (await c.post("/dashboard/v1/evaluation/proposals/1/approve")).status_code == 401
