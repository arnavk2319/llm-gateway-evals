"""Quotas that survive restarts and hold across instances (ticket #29). Needs Postgres (TEST_DATABASE_URL)."""

from __future__ import annotations

import contextlib
import os
import uuid

import pytest
from conftest import chat, make_gateway, settle
from test_auth import bearer

from app.auth import generate_key, hash_key
from app.sinks import PostgresSink

pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


@pytest.fixture
async def acct():
    dsn = os.environ["TEST_DATABASE_URL"]
    own = PostgresSink(dsn)
    await own.open(migrate=True)
    uid = "usr_" + uuid.uuid4().hex[:12]
    key = generate_key()
    async with own.pool.connection() as conn:
        await conn.execute("INSERT INTO users (id, email, password_hash) VALUES (%s,%s,'x')", (uid, f"qt-{uid}@example.com"))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'k',%s,%s,%s)",
                           ("key_" + uid[4:], key[:12], hash_key(key), uid))
    yield dsn, own, uid, key
    async with own.pool.connection() as conn:
        await conn.execute("DELETE FROM spans WHERE user_id = %s", (uid,))
        await conn.execute("DELETE FROM api_keys WHERE user_id = %s", (uid,))
        await conn.execute("DELETE FROM users WHERE id = %s", (uid,))


@contextlib.asynccontextmanager
async def gateway(dsn, own, **kw):
    """A fresh gateway process on its own sink (the gateway closes the sink it is given on shutdown)."""
    sink = PostgresSink(dsn)
    await sink.open(migrate=True)
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, auth="required", **kw) as pair:
        yield pair


async def post(c, key, text="hi"):
    return await c.post("/v1/chat/completions", json=chat(text), headers=bearer(key))


@pg
async def test_the_daily_limit_holds_after_a_restart(acct):
    dsn, own, uid, key = acct
    async with gateway(dsn, own, user_daily_requests=2) as (c, _):
        assert (await post(c, key)).status_code == 200 and (await post(c, key)).status_code == 200
        await settle()
        assert (await post(c, key)).status_code == 429
    # a new process: nothing in memory, the stored records still say two requests were made today
    async with gateway(dsn, own, user_daily_requests=2) as (c, _):
        blocked = await post(c, key)
        assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "quota_exceeded"
        assert 1 <= int(blocked.headers["retry-after"]) <= 86400


@pg
async def test_requests_not_yet_stored_still_count(acct):
    dsn, own, uid, key = acct
    async with gateway(dsn, own, user_daily_requests=3) as (c, _):
        codes = [(await post(c, key)).status_code for _ in range(5)]  # no settle: the stored count lags behind
        assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]


@pg
async def test_the_30_day_request_limit_and_the_daily_token_limit(acct, monkeypatch):
    dsn, own, uid, key = acct
    monkeypatch.setattr("app.auth._USAGE_TTL_S", 0.0)  # tokens are only known once a call ends, so they lag by the cache time
    async with gateway(dsn, own, user_monthly_requests=2) as (c, _):
        assert (await post(c, key)).status_code == 200 and (await post(c, key)).status_code == 200
        await settle()
        assert (await post(c, key)).status_code == 429
    async with own.pool.connection() as conn:
        await conn.execute("UPDATE spans SET created_at = now() - interval '40 days' WHERE user_id = %s", (uid,))
    async with gateway(dsn, own, user_monthly_requests=2) as (c, _):
        assert (await post(c, key)).status_code == 200  # the old requests left the window
    await settle()
    async with own.pool.connection() as conn:
        await conn.execute("DELETE FROM spans WHERE user_id = %s", (uid,))
    async with gateway(dsn, own, user_daily_tokens=1) as (c, _):
        assert (await post(c, key)).status_code == 200
        await settle()
        blocked = await post(c, key)
        assert blocked.status_code == 429 and "tokens" in blocked.json()["error"]["message"]


@pg
async def test_one_users_usage_does_not_count_against_another(acct):
    dsn, own, uid, key = acct
    other = "usr_" + uuid.uuid4().hex[:12]
    okey = generate_key()
    async with own.pool.connection() as conn:
        await conn.execute("INSERT INTO users (id, email, password_hash) VALUES (%s,%s,'x')", (other, f"qt-{other}@example.com"))
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'k',%s,%s,%s)",
                           ("key_" + other[4:], okey[:12], hash_key(okey), other))
    try:
        async with gateway(dsn, own, user_daily_requests=1) as (c, _):
            assert (await post(c, key)).status_code == 200
            assert (await post(c, key)).status_code == 429
            assert (await post(c, okey)).status_code == 200
    finally:
        async with own.pool.connection() as conn:
            await conn.execute("DELETE FROM spans WHERE user_id = %s", (other,))
            await conn.execute("DELETE FROM api_keys WHERE user_id = %s", (other,))
            await conn.execute("DELETE FROM users WHERE id = %s", (other,))


@pg
async def test_the_usage_endpoint_shows_used_and_limit(acct):
    dsn, own, uid, key = acct
    async with gateway(dsn, own, user_daily_requests=10, dashboard_token="d" * 40) as (c, _):
        assert (await post(c, key)).status_code == 200
        await settle()
        r = await c.get(f"/dashboard/v1/users/{uid}/usage", headers={"authorization": "Bearer " + "d" * 40})
        d = r.json()
        assert d["dailyRequests"] == {"used": 1, "limit": 10} and d["requests30d"]["used"] == 1 and d["dailyTokens"]["limit"] == 0
        assert (await c.get(f"/dashboard/v1/users/{uid}/usage")).status_code == 401


@pg
async def test_provider_calls_come_from_the_attempt_records(acct):
    from datetime import UTC, datetime

    dsn, own, uid, key = acct
    day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    probe = PostgresSink(dsn)
    await probe.open(migrate=True)
    before = (await probe.provider_calls_since(day_start)).get("mock", 0)
    async with gateway(dsn, own) as (c, _):
        for _ in range(3):
            assert (await post(c, key)).status_code == 200
        await settle()
    after = (await probe.provider_calls_since(day_start)).get("mock", 0)
    await probe.close()
    assert after - before == 3
