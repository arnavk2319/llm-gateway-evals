"""Data lifecycle (ticket #31): retention, account export, account deletion. Needs Postgres (TEST_DATABASE_URL)."""

from __future__ import annotations

import os
import uuid

import pytest
from conftest import chat, make_gateway, settle
from test_auth import bearer

from app.auth import generate_key, hash_key
from app.control_plane.store import ControlPlaneStore
from app.sinks import PostgresSink

TOKEN = "d" * 40
AUTH = {"authorization": f"Bearer {TOKEN}"}
pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


async def _user(own: PostgresSink, tag: str) -> tuple[str, str]:
    uid = "usr_" + uuid.uuid4().hex[:12]
    key = generate_key()
    async with own.pool.connection() as conn:
        await conn.execute("INSERT INTO users (id, email, password_hash) VALUES (%s,%s,'secret-hash')", (uid, f"lc-{tag}-{uid}@example.com"))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'k',%s,%s,%s)",
                           ("key_" + uid[4:], key[:12], hash_key(key), uid))
    return uid, key


@pytest.fixture
async def world():
    dsn = os.environ["TEST_DATABASE_URL"]
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    async with own.pool.connection() as conn:
        for t in ("control_plane_state", "control_plane_runs", "eval_scores", "human_labels", "span_content", "attempts", "spans", "runs", "log_events"):
            await conn.execute(f"DELETE FROM {t}")
        await conn.execute("DELETE FROM api_keys WHERE user_id IN (SELECT id FROM users WHERE email LIKE 'lc-%')")
        await conn.execute("DELETE FROM users WHERE email LIKE 'lc-%'")
    async with make_gateway(sink_obj=own, sink="postgres", database_url=dsn, dashboard_token=TOKEN, auth="required") as (c, _):
        yield c, own


@pg
async def test_export_returns_only_that_account_and_never_secrets(world):
    c, own = world
    alice, akey = await _user(own, "a")
    bob, bkey = await _user(own, "b")
    for _ in range(2):
        assert (await c.post("/v1/chat/completions", json=chat("hello a"), headers=bearer(akey))).status_code == 200
    assert (await c.post("/v1/chat/completions", json=chat("hello b"), headers=bearer(bkey))).status_code == 200
    await settle()
    data = (await c.get(f"/dashboard/v1/users/{alice}/export", headers=AUTH)).json()
    assert data["account"]["id"] == alice and len(data["requests"]) == 2 and len(data["api_keys"]) == 1
    blob = str(data)
    assert "secret-hash" not in blob and hash_key(akey) not in blob and akey not in blob and bob not in blob
    assert (await c.get("/dashboard/v1/users/usr_000000000000/export", headers=AUTH)).status_code == 404
    assert (await c.get(f"/dashboard/v1/users/{alice}/export")).status_code == 401


@pg
async def test_deleting_an_account_removes_everything_stamped_with_it_and_nothing_else(world):
    c, own = world
    alice, akey = await _user(own, "a")
    bob, bkey = await _user(own, "b")
    for key in (akey, bkey):
        assert (await c.post("/v1/chat/completions", json=chat("hi"), headers=bearer(key))).status_code == 200
    await settle()
    async with own.pool.connection() as conn:
        await conn.execute("INSERT INTO log_events (source, kind, severity, message, user_id) VALUES ('gateway','x','info','m',%s)", (alice,))
    r = await c.delete(f"/dashboard/v1/users/{alice}", headers=AUTH)
    assert r.status_code == 200 and r.json()["deleted"]["user"] == 1 and r.json()["deleted"]["requests"] == 1
    async with own.pool.connection() as conn:
        async def count(q, *a):
            cur = await conn.execute(q, a)
            return (await cur.fetchone())[0]
        assert await count("SELECT count(*) FROM users WHERE id = %s", alice) == 0
        assert await count("SELECT count(*) FROM api_keys WHERE user_id = %s", alice) == 0
        assert await count("SELECT count(*) FROM spans WHERE user_id = %s", alice) == 0
        assert await count("SELECT count(*) FROM log_events WHERE user_id = %s", alice) == 0
        assert await count("SELECT count(*) FROM users WHERE id = %s", bob) == 1  # the other account is untouched
        assert await count("SELECT count(*) FROM spans WHERE user_id = %s", bob) == 1
    assert (await c.delete(f"/dashboard/v1/users/{alice}", headers=AUTH)).status_code == 404
    assert (await c.delete(f"/dashboard/v1/users/{alice}")).status_code == 401


@pg
async def test_retention_deletes_old_rows_keeps_labelled_spans_and_recent_ones(world):
    c, own = world
    uid, key = await _user(own, "r")
    for _ in range(3):
        assert (await c.post("/v1/chat/completions", json=chat("hi"), headers=bearer(key))).status_code == 200
    await settle()
    async with own.pool.connection() as conn:
        cur = await conn.execute("SELECT span_id FROM spans WHERE user_id = %s ORDER BY created_at", (uid,))
        ids = [r[0] for r in await cur.fetchall()]
        old, labelled, recent = ids[0], ids[1], ids[2]
        await conn.execute("UPDATE spans SET created_at = now() - interval '40 days' WHERE span_id IN (%s,%s)", (old, labelled))
        await conn.execute("INSERT INTO human_labels (span_id, task_type, rater, score) VALUES (%s,'chat','me',4)", (labelled,))
        await conn.execute("INSERT INTO log_events (ts, source, kind, severity, message) VALUES (now() - interval '45 days','gateway','x','info','old')")
        await conn.execute("INSERT INTO log_events (source, kind, severity, message) VALUES ('gateway','x','info','new')")
    store = ControlPlaneStore(own.pool)
    out = await store.prune_old(30)
    assert out["spans"] >= 1 and out["log_events"] == 1
    assert (await store.prune_old(0)) == {"spans": 0, "runs": 0, "log_events": 0, "auth_tokens": 0}  # 0 keeps everything
    async with own.pool.connection() as conn:
        cur = await conn.execute("SELECT span_id FROM spans WHERE user_id = %s", (uid,))
        left = {r[0] for r in await cur.fetchall()}
    assert old not in left and recent in left and labelled in left  # a person's label keeps its span
