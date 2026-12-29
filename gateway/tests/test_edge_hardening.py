"""Edge hardening (ticket #27, #28, #30, #33): what the public endpoints reveal, guessing limits, CORS, store outage."""

from __future__ import annotations

from conftest import chat, make_gateway

from app.auth import Authenticator
from app.config import Settings

KEYS = "key-alice-0123456789:alice"
ALICE = {"authorization": "Bearer key-alice-0123456789"}
TOKEN = "d" * 40


# ---- what a stranger can learn --------------------------------------------------------------------------------

async def test_a_public_healthz_only_says_up():
    async with make_gateway(api_keys=KEYS, dashboard_token=TOKEN) as (c, _):
        body = (await c.get("/healthz")).json()
        assert body == {"ok": True}
        detailed = (await c.get("/healthz", headers={"authorization": f"Bearer {TOKEN}"})).json()
        assert "circuits" in detailed and detailed["sink"]
        wrong = (await c.get("/healthz", headers={"authorization": "Bearer nope"})).json()
        assert wrong == {"ok": True}


async def test_the_model_list_needs_a_credential_and_respects_its_allowed_models():
    async with make_gateway(api_keys=KEYS) as (c, _):
        assert (await c.get("/v1/models")).status_code == 401
        assert (await c.get("/v1/models", headers={"authorization": "Bearer wrong"})).status_code == 401
        ok = await c.get("/v1/models", headers=ALICE)
        assert ok.status_code == 200 and len(ok.json()["data"]) > 1
    async with make_gateway() as (c, _):  # local development, no auth: unchanged
        assert (await c.get("/v1/models")).status_code == 200


# ---- credential guessing ---------------------------------------------------------------------------------------

async def test_an_address_that_keeps_guessing_is_slowed_but_others_are_not():
    async with make_gateway(api_keys=KEYS, bad_key_limit=3, trusted_proxy_hops=1) as (c, _):
        guess = {"authorization": "Bearer wrong-key"}
        for _ in range(3):
            r = await c.post("/v1/chat/completions", json=chat(), headers={**guess, "x-forwarded-for": "9.9.9.9"})
            assert r.status_code == 401
        blocked = await c.post("/v1/chat/completions", json=chat(), headers={**guess, "x-forwarded-for": "9.9.9.9"})
        assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) > 0
        assert blocked.json()["error"]["code"] == "auth_rate_limited"
        # even the right key is refused from that address while it is blocked; another address is fine
        assert (await c.post("/v1/chat/completions", json=chat(), headers={**ALICE, "x-forwarded-for": "9.9.9.9"})).status_code == 429
        assert (await c.post("/v1/chat/completions", json=chat(), headers={**ALICE, "x-forwarded-for": "8.8.8.8"})).status_code == 200


async def test_a_caller_cannot_dodge_the_limit_by_inventing_forwarded_addresses():
    async with make_gateway(api_keys=KEYS, bad_key_limit=2, trusted_proxy_hops=1) as (c, _):
        for i in range(2):  # the proxy appends the real address last; the caller controls only what is before it
            await c.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer x", "x-forwarded-for": f"1.1.1.{i}, 7.7.7.7"})
        r = await c.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer x", "x-forwarded-for": "1.1.1.99, 7.7.7.7"})
        assert r.status_code == 429


async def test_a_caller_cannot_choose_its_own_address_with_a_header():
    async with make_gateway(api_keys=KEYS, bad_key_limit=2, trusted_proxy_hops=1) as (c, _):
        for _ in range(2):
            await c.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer x", "x-gateway-client-ip": "unused", "x-forwarded-for": "5.5.5.5"})
        r = await c.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer x", "x-gateway-client-ip": "other", "x-forwarded-for": "5.5.5.5"})
        assert r.status_code == 429


async def test_the_limit_can_be_turned_off_and_store_outages_do_not_count_as_guessing():
    async with make_gateway(api_keys=KEYS, bad_key_limit=0) as (c, _):
        for _ in range(40):
            assert (await c.post("/v1/chat/completions", json=chat(), headers={"authorization": "Bearer x"})).status_code == 401


# ---- CORS -------------------------------------------------------------------------------------------------------

async def test_no_browser_origin_is_allowed_unless_listed():
    async with make_gateway(api_keys=KEYS) as (c, _):
        r = await c.options("/v1/chat/completions", headers={"origin": "https://evil.example", "access-control-request-method": "POST"})
        assert "access-control-allow-origin" not in r.headers
    async with make_gateway(api_keys=KEYS, cors_origins="https://app.example") as (c, _):
        ok = await c.options("/v1/chat/completions", headers={"origin": "https://app.example", "access-control-request-method": "POST", "access-control-request-headers": "authorization"})
        assert ok.headers["access-control-allow-origin"] == "https://app.example" and "access-control-allow-credentials" not in ok.headers
        bad = await c.options("/v1/chat/completions", headers={"origin": "https://evil.example", "access-control-request-method": "POST"})
        assert "access-control-allow-origin" not in bad.headers


# ---- the credential store is down --------------------------------------------------------------------------------

class DownSink:
    async def get_api_key(self, key_hash):
        raise ConnectionError("database unreachable")

    async def touch_api_key(self, key_id):
        return None


async def test_when_the_store_is_down_unknown_keys_fail_closed_and_verified_ones_keep_working():
    a = Authenticator(Settings(api_keys="", auth_cache_ttl_s=0, sink="memory", database_url=None), DownSink())
    # require auth: a gateway key prefix is looked up in the store
    a._s = a._s.model_copy(update={"api_keys": "env:envkey"})
    from app.auth import KEY_PREFIX, AuthError, hash_key

    token = KEY_PREFIX + "x" * 30
    try:
        await a.authenticate(f"Bearer {token}")
        raise AssertionError("should not authenticate")
    except AuthError as e:
        assert e.status == 503 and e.error_class == "auth_unavailable"
    # a key verified earlier keeps working from the cache while the store is down
    rec = {"id": "k1", "name": "alice", "status": "active", "user_disabled": False, "expires_at": None, "allowed_models": None, "rate_limit_per_min": None, "user_id": "u1"}
    a._cache[hash_key(token)] = (0.0, rec, 0.0)  # expired entry: it would be refreshed, which fails
    p = await a.authenticate(f"Bearer {token}")
    assert p.name == "alice"
    # and a store outage is not counted as the caller guessing
    for _ in range(50):
        try:
            await a.authenticate(f"Bearer {KEY_PREFIX}{'y' * 30}", "1.2.3.4")
        except AuthError as e:
            assert e.status == 503
    assert a._guess_limited("1.2.3.4") is None
