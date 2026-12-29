"""Runtime kill switches (ticket #78)."""

from __future__ import annotations

import os

import pytest
from conftest import chat, make_gateway

from app.config import DATA_DIR
from app.flags import Flags, FlagStore
from app.policy import load_policy_file

TOKEN = "t" * 40
AUTH = {"authorization": f"Bearer {TOKEN}", "x-dashboard-actor": "admin@example.com"}
NOW = "2026-12-29T10:00:00+00:00"


def policy():
    return load_policy_file(DATA_DIR / "seed_policy.yaml")


# ---- the overlay ------------------------------------------------------------------------------------


async def test_overlay_drops_disabled_models_and_providers():
    fs, p = FlagStore(), policy()
    flags = await fs.update({"disabled_models": ["mock/small"]}, "a", NOW)
    out = fs.overlay(p, flags)
    assert "mock/small" not in {m.id for m in out.models} and len(out.models) == len(p.models) - 1
    flags = await fs.update({"disabled_providers": ["mock"]}, "a", NOW)
    assert not {m for m in fs.overlay(p, flags).models if m.provider == "mock"}
    assert len(p.models) > len(fs.overlay(p, flags).models)  # the policy itself is untouched


async def test_overlay_is_free_when_nothing_is_set_and_cached_otherwise():
    fs, p = FlagStore(), policy()
    assert fs.overlay(p, Flags()) is p
    flags = await fs.update({"disabled_models": ["mock/large"]}, "a", NOW)
    assert fs.overlay(p, flags) is fs.overlay(p, flags)


async def test_update_keeps_keys_that_were_not_sent():
    fs = FlagStore()
    await fs.update({"canary_off": True, "note": "incident 12"}, "a", NOW)
    flags = await fs.update({"disabled_models": ["mock/small"]}, "b", NOW)
    assert flags.canary_off and flags.note == "incident 12" and flags.disabled_models == {"mock/small"}
    assert flags.updated_by == "b"


class BrokenStore:
    def __init__(self):
        self.value = {"disabled_models": ["mock/small"]}
        self.down = False

    async def get_state(self, key):
        if self.down:
            raise RuntimeError("database down")
        return self.value

    async def set_state(self, key, value):
        self.value = value


async def test_a_database_outage_keeps_the_last_flags():
    store = BrokenStore()
    fs = FlagStore(store, ttl_s=0.0)
    assert (await fs.current()).disabled_models == {"mock/small"}
    store.down = True
    assert (await fs.current()).disabled_models == {"mock/small"}  # not reset to "nothing disabled"


# ---- the hot path -----------------------------------------------------------------------------------


async def test_a_disabled_model_is_not_routed_to():
    async with make_gateway() as (c, _):
        assert (await c.post("/v1/chat/completions", json=chat("hello there"))).headers["x-gateway-model"] == "mock/small"
        await c.app.state.rt.deps.flags.update({"disabled_models": ["mock/small"]}, "a", NOW)
        r = await c.post("/v1/chat/completions", json=chat("hello there"))
        assert r.status_code == 200 and r.headers["x-gateway-model"] != "mock/small"


async def test_switching_back_restores_routing():
    async with make_gateway() as (c, _):
        flags = c.app.state.rt.deps.flags
        await flags.update({"disabled_models": ["mock/small"]}, "a", NOW)
        await flags.update({"disabled_models": []}, "a", NOW)
        assert (await c.post("/v1/chat/completions", json=chat("hello there"))).headers["x-gateway-model"] == "mock/small"


async def test_a_pinned_disabled_model_is_refused_not_served():
    async with make_gateway() as (c, _):
        await c.app.state.rt.deps.flags.update({"disabled_models": ["mock/large"]}, "a", NOW)
        r = await c.post("/v1/chat/completions", json=chat("hi", model="mock/large"))
        assert r.status_code >= 400 and r.headers.get("x-gateway-model") != "mock/large"


# ---- the dashboard API ------------------------------------------------------------------------------


async def test_flags_api_needs_the_token_and_lists_names():
    async with make_gateway(dashboard_token=TOKEN) as (c, _):
        assert (await c.get("/dashboard/v1/flags")).status_code == 401
        body = (await c.get("/dashboard/v1/flags", headers=AUTH)).json()
        assert body["canaryOff"] is False and "mock" in body["providers"]
        assert {"id": "mock/small", "provider": "mock"} in body["models"]


async def test_flags_api_sets_validates_and_audits():
    async with make_gateway(dashboard_token=TOKEN) as (c, sink):
        r = await c.put("/dashboard/v1/flags", headers=AUTH, json={"disabledModels": ["mock/small"], "note": "bad outputs"})
        assert r.status_code == 200 and r.json()["disabledModels"] == ["mock/small"] and r.json()["updatedBy"] == "admin@example.com"
        assert (await c.post("/v1/chat/completions", json=chat("hello there"))).headers["x-gateway-model"] != "mock/small"
        assert (await c.put("/dashboard/v1/flags", headers=AUTH, json={"disabledModels": ["nope/x"]})).status_code == 422
        assert (await c.put("/dashboard/v1/flags", headers=AUTH, json={"disabledProviders": ["nope"]})).status_code == 422
        assert (await c.put("/dashboard/v1/flags", headers=AUTH, json={})).status_code == 422
        assert (await c.put("/dashboard/v1/flags", headers=AUTH, json={"surprise": 1})).status_code == 422
        actions = [e.tags.get("action") for e in sink.logs if e.kind == "admin_action"]
        assert actions == ["flags.update"]  # only the accepted change is audited
        (changed,) = [e for e in sink.logs if e.kind == "flags_changed"]
        assert changed.payload["before"]["disabledModels"] == [] and changed.payload["after"]["disabledModels"] == ["mock/small"]


async def test_canary_off_flag_stops_canary_serving(monkeypatch):
    async with make_gateway() as (c, _):
        rt = c.app.state.rt
        calls = []

        async def canary():
            calls.append(1)
            return None

        monkeypatch.setattr(rt.policy_store, "canary", canary)
        await c.post("/v1/chat/completions", json=chat("hello"))
        await rt.deps.flags.update({"canary_off": True}, "a", NOW)
        await c.post("/v1/chat/completions", json=chat("hello"))
        assert len(calls) == 1  # the second request never asked for a canary


# ---- shared state and the pause switch, against a real Postgres ---------------------------------------

PG = pytest.mark.skipif(not os.environ.get("TEST_DATABASE_URL"), reason="TEST_DATABASE_URL not set")


@PG
async def test_flags_are_shared_between_instances_and_pause_stops_ticks():
    from app.control_plane.graph import CPContext
    from app.control_plane.runtime import ControlPlane
    from app.control_plane.store import ControlPlaneStore
    from app.sinks import PostgresSink

    sink = PostgresSink(os.environ["TEST_DATABASE_URL"])
    await sink.open(migrate=True)
    try:
        store = ControlPlaneStore(sink.pool)
        await store.delete_state("runtime_flags")
        a, b = FlagStore(store, ttl_s=0.0), FlagStore(store, ttl_s=0.0)  # two gateway instances
        await a.update({"control_plane_paused": True, "disabled_providers": ["groq"]}, "admin", NOW)
        seen = await b.current()
        assert seen.control_plane_paused and seen.disabled_providers == {"groq"} and seen.updated_by == "admin"
        cp = ControlPlane(CPContext(store=store, settle_s=0.0, extras={"flags": b}))
        assert (await cp.start("cron")).status == "paused" and (await cp.status())["paused"] is True
        assert await store.recent_runs(1) == [] or (await store.recent_runs(1))[0]["status"] != "running"
        await a.update({"control_plane_paused": False}, "admin", NOW)
        assert (await cp.tick("manual")).status in ("completed", "partial")
    finally:
        await sink.close()
