"""Optional async jobs (ticket #80). Needs Postgres (TEST_DATABASE_URL)."""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid

import pytest
from conftest import chat, make_gateway
from test_auth import bearer

from app.auth import generate_key, hash_key
from app.sinks import PostgresSink

pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


async def make_account(own, tag):
    uid = "usr_" + uuid.uuid4().hex[:12]
    key = generate_key()
    async with own.pool.connection() as conn:
        await conn.execute("INSERT INTO users (id, email, password_hash) VALUES (%s,%s,'x')", (uid, f"{tag}-{uid}@example.com"))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'k',%s,%s,%s)",
                           ("key_" + uid[4:], key[:12], hash_key(key), uid))
    return uid, key


@pytest.fixture
async def acct():
    dsn = os.environ["TEST_DATABASE_URL"]
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    a, b = await make_account(own, "ja"), await make_account(own, "jb")
    yield dsn, own, a, b
    async with own.pool.connection() as conn:
        for uid, _ in (a, b):
            await conn.execute("DELETE FROM jobs WHERE owner = %s", (uid,))
            await conn.execute("DELETE FROM spans WHERE user_id = %s", (uid,))
            await conn.execute("DELETE FROM api_keys WHERE user_id = %s", (uid,))
            await conn.execute("DELETE FROM users WHERE id = %s", (uid,))
    await own.close()


@contextlib.asynccontextmanager
async def gateway(dsn, **kw):
    sink = PostgresSink(dsn)
    await sink.open(migrate=True)
    cfg = dict(auth="required", jobs_enabled=True, jobs_poll_s=0.05)
    cfg.update(kw)
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, **cfg) as pair:
        yield pair


async def wait_for(c, key, job_id, want=("succeeded", "failed", "canceled"), limit_s=10.0):
    end = asyncio.get_running_loop().time() + limit_s
    while True:
        r = await c.get(f"/v1/jobs/{job_id}", headers=bearer(key))
        if r.status_code != 200 or r.json()["status"] in want:
            return r
        assert asyncio.get_running_loop().time() < end, f"job stuck: {r.json()}"
        await asyncio.sleep(0.05)


@pg
async def test_a_job_is_accepted_run_and_its_result_fetched(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        r = await c.post("/v1/jobs", json=chat("hello there"), headers=bearer(key))
        assert r.status_code == 202 and r.json()["status"] in ("queued", "running", "succeeded")
        job = r.json()
        assert job["id"].startswith("job_") and r.headers["location"] == f"/v1/jobs/{job['id']}"
        done = (await wait_for(c, key, job["id"])).json()
        assert done["status"] == "succeeded" and done["result"]["choices"][0]["message"]["content"].startswith("[mock/small]")
        assert (await c.get("/v1/jobs", headers=bearer(key))).json()["data"][0]["id"] == job["id"]


@pg
async def test_the_job_runs_as_its_owner_and_is_a_normal_measured_request(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        job = (await c.post("/v1/jobs", json=chat("hello there"), headers={**bearer(key), "x-task-type": "chat"})).json()
        await wait_for(c, key, job["id"])
        await asyncio.sleep(0.2)
    async with own.pool.connection() as conn:
        cur = await conn.execute("SELECT user_id, run_id, status, origin FROM spans WHERE user_id = %s", (uid,))
        rows = await cur.fetchall()
    assert rows and rows[0][0] == uid and rows[0][1] == job["id"] and rows[0][2] == "ok" and rows[0][3] == "external"


@pg
async def test_no_credential_is_stored_and_the_prompt_goes_when_the_job_ends(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        job = (await c.post("/v1/jobs", json=chat("a private question"), headers=bearer(key))).json()
        await wait_for(c, key, job["id"])
    async with own.pool.connection() as conn:
        cur = await conn.execute("SELECT principal::text, headers::text, request::text FROM jobs WHERE id = %s", (job["id"],))
        principal, headers, request = await cur.fetchone()
    assert key not in principal + headers + request and hash_key(key) in principal  # the hash only, to recheck the key later
    assert "private" not in request  # a finished job keeps its result, not its prompt


@pg
async def test_jobs_are_private_to_their_owner(acct):
    dsn, own, (uid, key), (uid2, key2) = acct
    async with gateway(dsn) as (c, _):
        job = (await c.post("/v1/jobs", json=chat("hi"), headers=bearer(key))).json()
        assert (await c.get(f"/v1/jobs/{job['id']}", headers=bearer(key2))).status_code == 404
        assert (await c.delete(f"/v1/jobs/{job['id']}", headers=bearer(key2))).status_code == 404
        assert (await c.get("/v1/jobs", headers=bearer(key2))).json()["data"] == []
        assert (await c.get(f"/v1/jobs/{job['id']}")).status_code == 401  # no credential at all


@pg
async def test_a_stream_or_an_empty_request_is_refused_at_submit(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        assert (await c.post("/v1/jobs", json={**chat("hi"), "stream": True}, headers=bearer(key))).status_code == 400
        assert (await c.post("/v1/jobs", json={"model": "auto", "messages": []}, headers=bearer(key))).status_code == 400


@pg
async def test_each_owner_is_bounded_and_the_queue_is_capped(acct):
    dsn, own, (uid, key), (uid2, key2) = acct
    async with gateway(dsn, jobs_workers=1, jobs_max_active_per_user=2, jobs_poll_s=30, mock_latency_scale=1.0) as (c, _):
        # a worker that is slow (30 s poll) leaves jobs queued, so the per-owner limit is what answers
        first = [await c.post("/v1/jobs", json=chat(f"q{i}"), headers=bearer(key)) for i in range(2)]
        assert [r.status_code for r in first] == [202, 202]
        over = await c.post("/v1/jobs", json=chat("q3"), headers=bearer(key))
        assert over.status_code == 429 and over.json()["error"]["code"] == "too_many_jobs" and over.headers["retry-after"]
        assert (await c.post("/v1/jobs", json=chat("other"), headers=bearer(key2))).status_code == 202  # others are not affected


@pg
async def test_the_whole_queue_is_capped(acct):
    dsn, own, (uid, key), (uid2, key2) = acct
    async with own.pool.connection() as conn:
        total = (await (await conn.execute("SELECT count(*) FROM jobs WHERE status IN ('queued','running')")).fetchone())[0]
    async with gateway(dsn, jobs_workers=1, jobs_max_queued=total + 1, jobs_poll_s=30, mock_latency_scale=1.0) as (c, _):
        assert (await c.post("/v1/jobs", json=chat("a"), headers=bearer(key))).status_code == 202
        full = await c.post("/v1/jobs", json=chat("b"), headers=bearer(key2))
        assert full.status_code == 503 and full.json()["error"]["code"] == "queue_full" and full.headers["retry-after"]


@pg
async def test_an_idempotency_key_returns_the_same_job(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        h = {**bearer(key), "idempotency-key": "order-42"}
        a = await c.post("/v1/jobs", json=chat("hello"), headers=h)
        b = await c.post("/v1/jobs", json=chat("hello"), headers=h)
        assert a.status_code == 202 and b.status_code == 200 and a.json()["id"] == b.json()["id"]
        assert b.headers["x-gateway-idempotent-replay"] == "true"


@pg
async def test_a_queued_job_can_be_canceled_and_a_finished_one_cannot(acct):
    dsn, own, (uid, key), _ = acct
    async with gateway(dsn, jobs_poll_s=30, jobs_workers=1) as (c, _):
        # take the only worker slot with a first job, then cancel a second that is still queued
        await c.post("/v1/jobs", json=chat("first"), headers=bearer(key))
        await asyncio.sleep(0.05)
        queued = (await c.post("/v1/jobs", json=chat("second"), headers=bearer(key))).json()
        gone = await c.delete(f"/v1/jobs/{queued['id']}", headers=bearer(key))
        assert gone.status_code == 200 and gone.json()["status"] == "canceled"
        assert (await c.delete(f"/v1/jobs/{queued['id']}", headers=bearer(key))).status_code == 409
    async with own.pool.connection() as conn:
        cur = await conn.execute("SELECT request::text FROM jobs WHERE id = %s", (queued["id"],))
        assert (await cur.fetchone())[0] == "{}"  # the prompt is dropped at once


@pg
async def test_a_revoked_key_fails_a_queued_job_instead_of_running_it(acct):
    from app.jobs import JobStore

    dsn, own, (uid, key), _ = acct
    store = JobStore(own.pool)
    jid = "job_" + uuid.uuid4().hex[:20]
    principal = {"name": "k", "key_id": "key_" + uid[4:], "auth_method": "api_key", "allowed_models": None, "rate_limit_per_min": None,
                 "user_id": uid, "eval_sampling": False, "key_hash": hash_key(key)}
    await store.submit(job_id=jid, owner=uid, request={"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, headers={},
                       principal=principal, idem=None, ttl_h=1, max_active=5, max_queued=100)
    async with own.pool.connection() as conn:
        await conn.execute("UPDATE api_keys SET status = 'revoked' WHERE user_id = %s", (uid,))
    async with gateway(dsn, auth_cache_ttl_s=0.0) as (c, _):
        for _i in range(100):
            async with own.pool.connection() as conn:
                cur = await conn.execute("SELECT status, error->>'code' FROM jobs WHERE id = %s", (jid,))
                status, code = await cur.fetchone()
            if status not in ("queued", "running"):
                break
            await asyncio.sleep(0.05)
    assert status == "failed" and code == "credential_revoked"
    async with own.pool.connection() as conn:
        assert (await (await conn.execute("SELECT count(*) FROM spans WHERE run_id = %s", (jid,))).fetchone())[0] == 0  # never ran


@pg
async def test_a_job_whose_worker_died_is_requeued_and_resumes(acct):
    from app.jobs import JobStore

    dsn, own, (uid, key), _ = acct
    store = JobStore(own.pool)
    jid = "job_" + uuid.uuid4().hex[:20]
    principal = {"name": "k", "key_id": "key_" + uid[4:], "auth_method": "api_key", "allowed_models": None, "rate_limit_per_min": None,
                 "user_id": uid, "eval_sampling": False, "key_hash": hash_key(key)}
    await store.submit(job_id=jid, owner=uid, request={"model": "auto", "messages": [{"role": "user", "content": "resume me"}]}, headers={},
                       principal=principal, idem=None, ttl_h=1, max_active=5, max_queued=100)
    claimed = await store.claim(lease_s=60)  # a worker takes it ...
    assert claimed and claimed["id"] == jid and claimed["attempts"] == 1
    async with own.pool.connection() as conn:  # ... and dies: its lease lapses
        await conn.execute("UPDATE jobs SET lease_until = now() - interval '1 second' WHERE id = %s", (jid,))
    assert (await store.maintain(max_attempts=3))["requeued"] >= 1
    async with gateway(dsn) as (c, _):
        done = (await wait_for(c, key, jid)).json()
    assert done["status"] == "succeeded" and done["attempts"] == 2


@pg
async def test_a_job_out_of_attempts_fails_and_an_expired_one_is_deleted(acct):
    from app.jobs import JobStore

    dsn, own, (uid, key), _ = acct
    store = JobStore(own.pool)
    principal = {"name": "k", "key_id": None, "auth_method": "env_key", "allowed_models": None, "rate_limit_per_min": None,
                 "user_id": uid, "eval_sampling": False, "key_hash": None}
    req = {"model": "auto", "messages": [{"role": "user", "content": "x"}]}
    lost, old = "job_" + uuid.uuid4().hex[:20], "job_" + uuid.uuid4().hex[:20]
    for jid in (lost, old):
        await store.submit(job_id=jid, owner=uid, request=req, headers={}, principal=principal, idem=None, ttl_h=1, max_active=5, max_queued=100)
    await store.claim(60)
    async with own.pool.connection() as conn:
        await conn.execute("UPDATE jobs SET status='running', attempts = 3, lease_until = now() - interval '1 second' WHERE id = %s", (lost,))
        await conn.execute("UPDATE jobs SET expires_at = now() - interval '1 second' WHERE id = %s", (old,))
    res = await store.maintain(max_attempts=3)
    assert res["failed"] >= 1 and res["expired"] >= 1
    row = await store.get(uid, lost)
    assert row and row["status"] == "failed" and row["error"]["type"] == "worker_lost"
    assert await store.get(uid, old) is None


@pg
async def test_deleting_the_account_deletes_its_jobs_and_export_includes_them(acct):
    from app.dashboard_store import DashboardStore

    dsn, own, (uid, key), _ = acct
    async with gateway(dsn) as (c, _):
        job = (await c.post("/v1/jobs", json=chat("export me"), headers=bearer(key))).json()
        await wait_for(c, key, job["id"])
    store = DashboardStore(own.pool, None)
    exported = await store.export_user(uid)
    assert exported and [j["id"] for j in exported["async_jobs"]] == [job["id"]]
    counts = await store.delete_user(uid)
    assert counts and counts["jobs"] == 1
    async with own.pool.connection() as conn:
        assert (await (await conn.execute("SELECT count(*) FROM jobs WHERE owner = %s", (uid,))).fetchone())[0] == 0


async def test_the_routes_do_not_exist_unless_jobs_are_enabled():
    async with make_gateway() as (c, _):
        assert (await c.post("/v1/jobs", json=chat("hi"))).status_code == 404


async def test_jobs_need_a_database():
    async with make_gateway(jobs_enabled=True) as (c, _):
        r = await c.post("/v1/jobs", json=chat("hi"))
        assert r.status_code == 503 and r.json()["error"]["code"] == "jobs_unavailable"
