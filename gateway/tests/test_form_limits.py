"""Per-address limits on the dashboard's public forms (ticket #28)."""

from __future__ import annotations

from conftest import make_gateway

from app.ratelimit import SlidingWindow

TOKEN = "d" * 40
AUTH = {"authorization": f"Bearer {TOKEN}"}


def test_the_window_counts_per_key_and_forgets_old_attempts():
    t = [0.0]
    w = SlidingWindow(2, 10.0, clock=lambda: t[0])
    assert w.hit("a") == (True, 0) and w.hit("a") == (True, 0)
    allowed, wait = w.hit("a")
    assert not allowed and 1 <= wait <= 10
    assert w.hit("b") == (True, 0)  # another address is unaffected
    t[0] = 11.0
    assert w.hit("a") == (True, 0)  # the window moved on


def test_a_zero_limit_is_off_and_memory_stays_bounded():
    assert all(SlidingWindow(0, 10.0).hit("a")[0] for _ in range(100))
    w = SlidingWindow(1, 10.0, max_keys=50)
    for i in range(500):
        w.hit(f"ip{i}")
    assert len(w._hits) <= 50


async def test_the_endpoint_needs_the_token_and_limits_each_form_separately():
    async with make_gateway(dashboard_token=TOKEN, signup_per_hour=2) as (c, _):
        body = {"action": "signup", "ip": "1.2.3.4"}
        assert (await c.post("/dashboard/v1/limits/hit", json=body)).status_code == 401
        assert (await c.post("/dashboard/v1/limits/hit", json=body, headers={"authorization": "Bearer nope"})).status_code == 401
        for _ in range(2):
            assert (await c.post("/dashboard/v1/limits/hit", json=body, headers=AUTH)).json()["data"]["allowed"] is True
        over = (await c.post("/dashboard/v1/limits/hit", json=body, headers=AUTH)).json()["data"]
        assert over["allowed"] is False and over["retryAfter"] > 0
        other = {"action": "login", "ip": "1.2.3.4"}  # a different form has its own count
        assert (await c.post("/dashboard/v1/limits/hit", json=other, headers=AUTH)).json()["data"]["allowed"] is True
        bad = await c.post("/dashboard/v1/limits/hit", json={"action": "nope", "ip": "x"}, headers=AUTH)
        assert bad.status_code == 422
