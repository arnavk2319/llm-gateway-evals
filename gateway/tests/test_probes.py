"""Per-model circuits and active probes (ticket #20)."""

from types import SimpleNamespace

from conftest import chat, make_gateway

from app.config import DATA_DIR, Settings
from app.policy import load_policy_file
from app.probes import probe_model, probe_once
from app.profile import TaskProfile
from app.providers.base import CallOutcome
from app.providers.health import ProviderHealth
from app.router import select_route

POLICY = load_policy_file(DATA_DIR / "seed_policy.yaml")


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


# ---- per-model circuits ---------------------------------------------------------------------------------------

def test_one_failing_model_is_taken_out_before_its_provider():
    h = ProviderHealth(failure_threshold=5, model_threshold=3, clock=Clock())
    for _ in range(2):
        assert h.record("p", "server_error", model="p/bad") is None
    assert "model p/bad" in (h.record("p", "server_error", model="p/bad") or "")
    assert h.open_models() == {"p/bad"} and h.open_providers() == set()  # the provider's other models keep serving


def test_failures_spread_over_models_still_open_the_provider():
    h = ProviderHealth(failure_threshold=4, model_threshold=3, clock=Clock())
    for i in range(4):
        h.record("p", "timeout", model=f"p/m{i}")
    assert h.open_providers() == {"p"}


def test_a_missing_model_opens_only_that_model_for_longer():
    clock = Clock()
    h = ProviderHealth(model_open_s=300, clock=clock)
    assert "not available" in (h.record("p", "model_unavailable", model="p/gone") or "")
    assert h.open_models() == {"p/gone"} and not h.is_open("p")
    clock.t += 299
    assert h.open_models() == {"p/gone"}
    clock.t += 2
    assert h.open_models() == set()


def test_the_router_skips_open_models_unless_nothing_else_is_left():
    prof = TaskProfile(task_type="chat")
    all_ids = {m.id for m in POLICY.available_models({})}
    first = select_route(POLICY, prof, env={})
    assert first is not None
    second = select_route(POLICY, prof, env={}, unhealthy_models={first.primary.id})
    assert second is not None and second.primary.id != first.primary.id
    last = select_route(POLICY, prof, env={}, unhealthy_models=all_ids)
    assert last is not None and "circuit-open:ignored" in last.relaxed


# ---- half-open trial and probes -------------------------------------------------------------------------------

def test_a_half_open_circuit_stays_closed_to_users_until_a_probe_succeeds():
    clock = Clock()
    h = ProviderHealth(failure_threshold=2, open_s=30, clock=clock)
    h.trial_gated = True
    h.record("p", "server_error")
    h.record("p", "server_error")
    clock.t += 31  # cooldown over
    assert h.is_open("p")  # still not offered to users
    assert h.due_probes(min_gap_s=10) == [("p", None)]
    h.note_probe("p", None, "server_error")  # a failed probe keeps it tripped
    assert h.is_open("p")
    clock.t += 31
    h.note_probe("p", None, "ok")
    assert not h.is_open("p") and h.due_probes() == []


def test_without_the_probe_loop_nothing_changes():
    clock = Clock()
    h = ProviderHealth(failure_threshold=2, open_s=30, clock=clock)
    h.record("p", "server_error")
    h.record("p", "server_error")
    clock.t += 31
    assert not h.is_open("p")  # half-open for the next real request, as before


def test_probes_are_spaced_and_idle_providers_only_when_asked():
    clock = Clock()
    h = ProviderHealth(clock=clock)
    h.record("p", "ok")
    assert h.due_probes(idle_after_s=0) == []
    clock.t += 301
    assert h.due_probes(idle_after_s=0) == []
    assert h.due_probes(idle_after_s=300) == [("p", None)]
    h.note_probe("p", None, "ok")
    assert h.due_probes(idle_after_s=300) == []  # just probed


def test_the_snapshot_says_what_state_each_circuit_is_in():
    clock = Clock()
    h = ProviderHealth(failure_threshold=2, model_threshold=2, clock=clock)
    h.record("p", "server_error", model="p/m")
    h.record("p", "server_error", model="p/m")
    snap = h.snapshot()
    assert snap["providers"]["p"]["state"] == "open" and snap["models"]["p/m"]["provider"] == "p"
    clock.t += 31
    assert h.snapshot()["providers"]["p"]["state"] == "half_open"


# ---- the probe pass --------------------------------------------------------------------------------------------

class FakeProvider:
    def __init__(self, ok=True):
        self.ok, self.calls = ok, []

    async def complete(self, spec, payload, *, timeout_s, extra):
        self.calls.append(payload)
        return CallOutcome(ok=True, body={}) if self.ok else CallOutcome(ok=False, error_class="server_error")


def deps_with(provider, h, **settings):
    async def get():
        return POLICY

    return SimpleNamespace(
        settings=Settings(**{"health_probes": "halfopen", **settings}), health=h,
        policy_store=SimpleNamespace(get=get), registry=SimpleNamespace(get=lambda name, spec: provider))


async def test_a_probe_sends_one_tiny_request_and_closes_the_circuit_on_success():
    clock = Clock()
    h = ProviderHealth(failure_threshold=2, open_s=30, clock=clock)
    h.trial_gated = True
    prov = POLICY.available_models({})[0].provider
    h.record(prov, "server_error")
    h.record(prov, "server_error")
    clock.t += 31
    fake = FakeProvider(ok=True)
    done = await probe_once(deps_with(fake, h))
    assert len(fake.calls) == 1 and fake.calls[0]["max_tokens"] == 1
    assert done[0]["ok"] and not h.is_open(prov)


async def test_a_failed_probe_keeps_the_circuit_closed_to_users():
    clock = Clock()
    h = ProviderHealth(failure_threshold=2, open_s=30, clock=clock)
    h.trial_gated = True
    prov = POLICY.available_models({})[0].provider
    h.record(prov, "server_error")
    h.record(prov, "server_error")
    clock.t += 31
    done = await probe_once(deps_with(FakeProvider(ok=False), h))
    assert not done[0]["ok"] and h.is_open(prov)


def test_the_probe_target_is_the_named_model_or_the_providers_cheapest():
    m = POLICY.available_models({})[0]
    assert probe_model(POLICY, m.provider, m.id).id == m.id
    cheapest = probe_model(POLICY, m.provider, None)
    assert cheapest is not None and cheapest.provider == m.provider
    assert probe_model(POLICY, "nope", None) is None


# ---- through the app ---------------------------------------------------------------------------------------------

async def test_healthz_shows_circuits_and_probes_can_be_turned_off():
    async with make_gateway() as (c, _):
        await c.post("/v1/chat/completions", json=chat())
        body = (await c.get("/healthz")).json()
        assert "providers" in body["circuits"] and body["circuits"]["providers"]
    async with make_gateway(health_probes="off") as (c, _):
        assert c.app.state.rt.deps.health.trial_gated is False


async def test_the_dashboard_can_read_circuit_state():
    token = "t" * 40
    async with make_gateway(dashboard_token=token) as (c, _):
        await c.post("/v1/chat/completions", json=chat())
        r = await c.get("/dashboard/v1/health/circuits", headers={"authorization": f"Bearer {token}"})
        assert r.status_code == 200 and r.json()["providers"]
        assert (await c.get("/dashboard/v1/health/circuits")).status_code in (401, 403)
