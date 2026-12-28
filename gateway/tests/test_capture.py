import os
import time

import pytest
from conftest import chat, make_gateway, settle
from test_auth import add_key, bearer

from app.capture import build_content, eligible
from app.config import Settings
from app.sinks import MemorySink, PostgresSink

SK = "sk-proj-" + "a1B2c3D4e5F6g7H8i9J0" * 2  # built at run time so no key-shaped literal sits in the source


def settings(**kw):
    return Settings(capture_content_rate=1.0, database_url=None, dashboard_token=None, **kw)


def state(**kw):
    from app.schemas import ChatMessage, ChatRequest

    req = ChatRequest(messages=[ChatMessage(role="user", content="what is 2+2?")])
    body = {"choices": [{"message": {"role": "assistant", "content": "4"}}]}
    base = {"final": {"kind": "json", "body": body}, "request": req, "eval_sampling": True, "origin": "external",
            "safety_notes": [], "sensitive": False}
    return {**base, **kw}


def test_nothing_is_captured_unless_enabled_and_consented():
    assert eligible(settings(), state())
    assert not eligible(Settings(capture_content_rate=0.0, database_url=None), state())
    assert not eligible(settings(), state(eval_sampling=False))
    assert eligible(settings(), state(eval_sampling=False, origin="internal"))  # the gateway's own calls


def test_streams_failures_and_sensitive_requests_are_never_captured():
    assert not eligible(settings(), state(final={"kind": "stream"}))
    assert not eligible(settings(), state(final={"kind": "error"}))
    assert not eligible(settings(), state(sensitive=True))
    for note in ("redacted:secrets", "redacted:pii", "sensitive:pii", "sensitive:requested"):
        assert not eligible(settings(), state(safety_notes=[note])), note
    assert eligible(settings(), state(safety_notes=["defanged:injection"]))


def test_the_rate_controls_the_sample():
    import random

    s = Settings(capture_content_rate=0.25, database_url=None)
    rng = random.Random(1)
    hits = sum(eligible(s, state(), rng) for _ in range(2000))
    assert 380 < hits < 620


def test_content_is_redacted_and_capped():
    from app.schemas import ChatMessage, ChatRequest

    req = ChatRequest(messages=[ChatMessage(role="user", content=f"key {SK} mail bob@example.com " + "x" * 300)])
    body = {"choices": [{"message": {"content": f"use {SK}", "tool_calls": [
        {"function": {"name": "f", "arguments": '{"to": "bob@example.com"}'}}]}}]}
    c = build_content(Settings(capture_content_rate=1.0, capture_max_chars=200, database_url=None),
                      state(request=req, final={"kind": "json", "body": body}))
    assert c is not None
    blob = str(c)
    assert SK not in blob and "bob@example.com" not in blob
    assert c["truncated"] is True and len(c["messages"][0]["content"]) <= 200
    assert "api_key" in c["redaction"]["secrets"] and "email" in c["redaction"]["pii"]
    assert c["tool_calls"][0]["name"] == "f" and c["expires_at"] > time.time() + 29 * 86400


async def test_a_consenting_users_call_is_captured_in_the_event_and_others_are_not():
    sink = MemorySink()
    yes = await add_key(sink, "yes", user_id="usr_aaaaaaaaaaaa", allow_eval_sampling=True)
    no = await add_key(sink, "no", user_id="usr_bbbbbbbbbbbb")
    async with make_gateway(sink_obj=sink, capture_content_rate=1.0, auth="required") as (c, s):
        assert (await c.post("/v1/chat/completions", json=chat("hello"), headers=bearer(yes))).status_code == 200
        assert (await c.post("/v1/chat/completions", json=chat("hello"), headers=bearer(no))).status_code == 200
        await settle()
    by_key = {e.api_key_name: e for e in s.events}
    assert by_key["yes"].content and by_key["yes"].content["messages"][0]["content"] == "hello"
    assert by_key["no"].content is None


async def test_capture_is_off_by_default():
    sink = MemorySink()
    yes = await add_key(sink, "yes", user_id="usr_aaaaaaaaaaaa", allow_eval_sampling=True)
    async with make_gateway(sink_obj=sink, auth="required") as (c, s):
        await c.post("/v1/chat/completions", json=chat("hello"), headers=bearer(yes))
        await settle()
    assert all(e.content is None for e in s.events)


pg = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


@pg
async def test_postgres_stores_content_and_withdrawing_consent_deletes_it():
    from app.auth import generate_key, hash_key
    from app.dashboard_store import DashboardStore

    dsn = os.environ["TEST_DATABASE_URL"]
    sink = PostgresSink(dsn)
    await sink.open(migrate=True)
    uid = "usr_" + os.urandom(6).hex()
    async with sink.pool.connection() as conn:
        await conn.execute("INSERT INTO users (id, email, password_hash, allow_eval_sampling) VALUES (%s, %s, 'x', true)",
                           (uid, f"{uid}@example.com"))
        key = generate_key()
        await conn.execute("INSERT INTO api_keys (id, name, key_prefix, key_hash, user_id) VALUES (%s,'k',%s,%s,%s)",
                           ("key_" + uid[4:], key[:12], hash_key(key), uid))
    async with make_gateway(sink_obj=sink, sink="postgres", database_url=dsn, capture_content_rate=1.0, auth="required") as (c, _):
        r = await c.post("/v1/chat/completions", json=chat("remember this"), headers=bearer(key))
        assert r.status_code == 200
        await settle()
    sink2 = PostgresSink(dsn)
    await sink2.open(migrate=False)
    async with sink2.pool.connection() as conn:
        cur = await conn.execute("SELECT messages->0->>'content', reply FROM span_content WHERE user_id = %s", (uid,))
        row = await cur.fetchone()
    assert row and row[0] == "remember this" and row[1]
    store = DashboardStore(sink2.pool, Settings(database_url=None, dashboard_token=None).admins)
    assert await store.set_eval_sampling(uid, False)
    async with sink2.pool.connection() as conn:
        cur = await conn.execute("SELECT count(*) FROM span_content WHERE user_id = %s", (uid,))
        assert (await cur.fetchone())[0] == 0
    await sink2.close()
