"""The admin audit log (ticket #33)."""

from __future__ import annotations

import httpx
from fastapi import FastAPI

from app.audit import KIND, AuditMiddleware, classify, clean_actor


class FakeSink:
    def __init__(self, fail: bool = False) -> None:
        self.logs: list = []
        self.fail = fail

    async def write_logs(self, logs):
        if self.fail:
            raise RuntimeError("database down")
        self.logs.extend(logs)


def make_app(sink):
    app = FastAPI()

    @app.delete("/dashboard/v1/users/{uid}")
    async def delete(uid: str):
        return {"ok": True}

    @app.post("/dashboard/v1/users/{uid}/disabled")
    async def disable(uid: str):
        from fastapi import HTTPException
        raise HTTPException(404, "no such user")

    @app.get("/dashboard/v1/users")
    async def users():
        return []

    @app.post("/dashboard/v1/limits/hit")
    async def hit():
        return {}

    app.add_middleware(AuditMiddleware)
    app.state.rt = type("RT", (), {"sink": sink})()
    return app


async def call(app, method, path, **kw):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://x") as c:
        return await c.request(method, path, **kw)


def test_only_admin_actions_are_classified():
    assert classify("DELETE", "/dashboard/v1/users/usr_abc")[0] == "user.delete"
    assert classify("POST", "/dashboard/v1/policies/12/activate") == ("policy.activate", {"version": "12"})
    assert classify("POST", "/dashboard/v1/evaluation/proposals/7/approve")[1] == {"version": "7", "decision": "approve"}
    assert classify("GET", "/dashboard/v1/users/usr_abc") is None
    assert classify("POST", "/dashboard/v1/limits/hit") is None
    assert classify("POST", "/dashboard/v1/users/usr_abc/login-failure") is None
    assert classify("DELETE", "/dashboard/v1/users/a/b/c") is None  # nothing matches loosely


def test_the_actor_is_cleaned():
    assert clean_actor(b"admin@example.com") == "admin@example.com"
    assert clean_actor(b"a\nb c<script>") == "a?b?c?script?"
    assert clean_actor(None) == "unknown" and len(clean_actor(b"x" * 500)) == 120


async def test_a_successful_action_is_recorded_with_its_actor_and_no_body():
    sink = FakeSink()
    r = await call(make_app(sink), "DELETE", "/dashboard/v1/users/usr_1", headers={"x-dashboard-actor": "admin@example.com"}, content=b"secret body")
    assert r.status_code == 200
    (ev,) = sink.logs
    assert ev.kind == KIND and ev.tags == {"action": "user.delete", "actor": "admin@example.com", "user": "usr_1"}
    assert "secret" not in str(ev.payload) and ev.payload["status"] == 200


async def test_failures_reads_and_unaudited_routes_leave_no_record():
    sink = FakeSink()
    app = make_app(sink)
    assert (await call(app, "POST", "/dashboard/v1/users/usr_1/disabled")).status_code == 404  # failed: nothing happened
    await call(app, "GET", "/dashboard/v1/users")
    await call(app, "POST", "/dashboard/v1/limits/hit")
    assert sink.logs == []


async def test_a_broken_audit_write_does_not_fail_the_action():
    r = await call(make_app(FakeSink(fail=True)), "DELETE", "/dashboard/v1/users/usr_1")
    assert r.status_code == 200
