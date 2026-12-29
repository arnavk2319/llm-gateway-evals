"""Per-provider daily request caps and soft tokens-per-minute caps (ticket #29)."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from conftest import chat, make_gateway

from app.load import LoadTracker
from app.provider_usage import refresh_once


def spec(**kw):
    return SimpleNamespace(**{"max_concurrency": None, "rpm_limit": None, "rpd_limit": None, "tpm_limit": None, **kw})


def test_a_daily_cap_counts_what_this_process_started_and_what_the_records_say():
    lt = LoadTracker()
    s = spec(rpd_limit=3)
    day = lt._utc_day()
    lt.set_stored_today({"p": 2}, day)  # the stored records already show two calls today (other instances, earlier)
    assert lt.has_capacity("p", s)
    slot = lt.acquire("p", s)
    assert slot is not None and lt.calls_today("p") == 3
    slot.release()
    assert not lt.has_capacity("p", s) and lt.acquire("p", s) is None
    assert 1 <= lt.retry_after("p", s) <= 3600


def test_a_refresh_does_not_double_count_calls_already_stored():
    lt = LoadTracker()
    s = spec(rpd_limit=100)
    lt.set_stored_today({"p": 10}, lt._utc_day())
    for _ in range(4):
        lt.acquire("p", s).release()
    assert lt.calls_today("p") == 14
    lt.set_stored_today({"p": 14}, lt._utc_day())  # the records caught up with those four
    assert lt.calls_today("p") == 14
    lt.acquire("p", s).release()
    assert lt.calls_today("p") == 15


def test_a_refresh_for_another_day_is_ignored():
    lt = LoadTracker()
    lt.set_stored_today({"p": 99}, "2001-01-01")
    assert lt.calls_today("p") == 0


def test_tokens_per_minute_is_soft_and_recovers():
    t = [0.0]
    lt = LoadTracker(clock=lambda: t[0])
    s = spec(tpm_limit=1000)
    assert lt.has_capacity("p", s)
    lt.note_tokens("p", 1200)  # one long call finishes and runs past the cap
    assert not lt.has_capacity("p", s) and lt.acquire("p", s) is None
    assert 1 <= lt.retry_after("p", s) <= 60
    t[0] = 61.0
    assert lt.has_capacity("p", s)


def test_providers_without_caps_are_unaffected():
    lt = LoadTracker()
    s = spec()
    lt.note_tokens("p", 10**9)
    for _ in range(50):
        assert lt.acquire("p", s) is not None


class FakeSink:
    def __init__(self, counts):
        self.counts = counts
        self.asked_since = None

    async def provider_calls_since(self, since):
        self.asked_since = since
        return self.counts


async def test_the_refresh_reads_only_when_some_provider_has_a_daily_cap():
    async with make_gateway() as (c, _):
        deps = c.app.state.rt.deps
        sink = FakeSink({"mock": 7})
        assert await refresh_once(deps, sink) is False and sink.asked_since is None  # the seed policy sets no daily cap
        pol = await deps.policy_store.get()
        pol.providers["mock"].rpd_limit = 5

        async def get():
            return pol
        deps.policy_store.get = get
        assert await refresh_once(deps, sink) is True
        assert sink.asked_since.date() == datetime.now(UTC).date() and deps.load.calls_today("mock") == 7


async def test_a_provider_at_its_daily_cap_is_skipped_and_the_answer_says_when_to_retry():
    async with make_gateway() as (c, _):
        deps = c.app.state.rt.deps
        pol = await deps.policy_store.get()
        pol.providers["mock"].rpd_limit = 2

        async def get():
            return pol
        deps.policy_store.get = get
        codes = [(await c.post("/v1/chat/completions", json=chat(f"q{i}"))).status_code for i in range(4)]
        assert codes[:2] == [200, 200] and codes[2:] == [503, 503]
        r = await c.post("/v1/chat/completions", json=chat("again"))
        assert r.json()["error"]["code"] == "overloaded" and int(r.headers["retry-after"]) >= 1
