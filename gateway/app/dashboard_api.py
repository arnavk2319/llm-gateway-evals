"""The dashboard's only way to data: /dashboard/v1 (see docs-internal/adr/0001).

Mounted only when GATEWAY_DASHBOARD_TOKEN is set (32+ characters). Every route needs that token as
a bearer credential, compared in constant time, and all of them answer 503 when the gateway has no
Postgres. The dashboard names *whose* data it wants (a user id, or none for the admin view); the SQL
and the scoping filter live in dashboard_store.py.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError

from .audit import clean_actor
from .config import Settings
from .control_plane import reports
from .dashboard_store import SEVERITIES, DashboardStore
from .events import LogEvent
from .policy import Policy
from .policy_registry import PolicyRegistry, diff_policies, fingerprint
from .ratelimit import SlidingWindow

log = logging.getLogger("gateway.dashboard")

USER_ID = r"^usr_[a-f0-9]{12}$"
KEY_ID = r"^key_[a-f0-9]{12}$"
HASH = r"^[a-f0-9]{64}$"

UserId = Annotated[str, Field(pattern=USER_ID)]
Version = Annotated[int, Path(ge=1)]
Hours = Annotated[int, Query(ge=1, le=720)]
Scope = Annotated[str | None, Query(alias="user", pattern=USER_ID, description="omit for the admin (all users) view")]


def _error(status: int, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail=message)


class _Body(BaseModel):
    model_config = {"extra": "forbid"}


class FlagPatch(_Body):
    """Only the keys sent change. Names are checked against the active policy so a typo cannot silently do nothing."""

    disabledProviders: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/-]{1,100}$")]] | None = Field(default=None, max_length=50)
    disabledModels: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/-]{1,100}$")]] | None = Field(default=None, max_length=100)
    canaryOff: bool | None = None
    controlPlanePaused: bool | None = None
    note: str | None = Field(default=None, max_length=200)


class Lookup(_Body):
    email: str = Field(min_length=3, max_length=254)


class NewUser(_Body):
    email: str = Field(min_length=3, max_length=254)
    passwordHash: str = Field(min_length=20, max_length=300)
    # True when the caller checked a valid admin invite code. Whether the address may be an admin is the
    # gateway's decision (app/admins.py), never the caller's.
    adminInvite: bool = False
    verified: bool = False
    role: Literal["user", "admin"] | None = Field(default=None, deprecated=True)  # ignored: old dashboards still send it


class Disabled(_Body):
    disabled: bool


class EvalSampling(_Body):
    enabled: bool


class PasswordHash(_Body):
    passwordHash: str = Field(min_length=20, max_length=300)


class IssueToken(_Body):
    purpose: Literal["verify", "reset"]
    tokenHash: str = Field(pattern=HASH)


class TokenCheck(_Body):
    purpose: Literal["verify", "reset"]
    tokenHash: str = Field(pattern=HASH)


class TokenOnly(_Body):
    tokenHash: str = Field(pattern=HASH)


class ResetPassword(_Body):
    tokenHash: str = Field(pattern=HASH)
    passwordHash: str = Field(min_length=20, max_length=300)


class NewKey(_Body):
    name: str = Field(pattern=r"^[A-Za-z0-9 _.\-]{1,60}$")
    expiresDays: int | None = Field(default=None, ge=1, le=365)
    models: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_.:/-]{1,100}$")]] = Field(default_factory=list, max_length=20)
    rpm: int | None = Field(default=None, ge=1)


class Tag(_Body):
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(max_length=200)


class LogFilter(_Body):
    hours: int = Field(default=24, ge=1, le=720)
    sources: list[str] = Field(default_factory=list, max_length=10)
    minSeverity: Literal["debug", "info", "warn", "error", "critical"] | None = None
    kinds: list[str] = Field(default_factory=list, max_length=20)
    q: str = Field(default="", max_length=200)
    run: str = Field(default="", max_length=100)
    span: str = Field(default="", max_length=100)
    tags: list[Tag] = Field(default_factory=list, max_length=8)
    page: int = Field(default=1, ge=1, le=1000)

    def as_dict(self) -> dict[str, Any]:
        d = self.model_dump()
        assert self.minSeverity is None or self.minSeverity in SEVERITIES
        return d


class LogQuery(_Body):
    filter: LogFilter
    user: str | None = Field(default=None, pattern=USER_ID)
    limit: int = Field(default=100, ge=1, le=50_000)  # exports ask for a lot


REF_KEY = r"^[A-Za-z0-9_.\-]{1,40}$"
ExternalRefs = Annotated[dict[Annotated[str, Field(pattern=REF_KEY)], Annotated[str, Field(max_length=200)]], Field(max_length=20)]


class NewPolicy(_Body):
    policy: dict[str, Any]
    activate: bool = False  # a new version is a draft unless this says otherwise
    notes: str | None = Field(default=None, max_length=1000)
    externalRefs: ExternalRefs = Field(default_factory=dict)


class LabelBody(_Body):
    spanId: str = Field(min_length=1, max_length=100)
    taskType: str = Field(min_length=1, max_length=40)
    rater: str = Field(min_length=1, max_length=60)
    score: int = Field(ge=1, le=5)
    note: str | None = Field(default=None, max_length=500)


class LimitHit(_Body):
    action: Literal["signup", "login", "forgot"]
    ip: str = Field(min_length=1, max_length=64)


class Adopt(_Body):
    by: str | None = Field(default=None, max_length=80)


class Decision(_Body):
    reason: str | None = Field(default=None, max_length=300)


class PolicyMeta(_Body):
    notes: str | None = Field(default=None, max_length=1000)
    externalRefs: ExternalRefs | None = None  # replaces the whole map when present


def build_router(settings: Settings) -> APIRouter:
    token = (settings.dashboard_token or "").encode()

    def _check_token(request: Request) -> None:
        header = request.headers.get("authorization", "")
        supplied = header[7:].strip().encode() if header[:7].lower() == "bearer " else b""
        if not supplied or not hmac.compare_digest(supplied, token):
            raise HTTPException(status_code=401, detail="unauthorized", headers={"www-authenticate": "Bearer"})

    def _sink(request: Request) -> Any:
        _check_token(request)
        sink = request.app.state.rt.sink
        if getattr(sink, "pool", None) is None:
            raise _error(503, "the dashboard API needs the Postgres sink")
        return sink

    async def authorize(request: Request) -> DashboardStore:
        return DashboardStore(_sink(request).pool, settings.admins)

    async def registry(request: Request) -> PolicyRegistry:
        return PolicyRegistry(_sink(request))

    router = APIRouter(prefix="/dashboard/v1", tags=["dashboard"])
    limiters = {
        "signup": SlidingWindow(settings.signup_per_hour, 3600.0),
        "login": SlidingWindow(settings.login_per_10min, 600.0),
        "forgot": SlidingWindow(settings.forgot_per_hour, 3600.0),
    }

    @router.post("/limits/hit")
    async def limits_hit(body: LimitHit, request: Request):
        """Count one attempt from a client address on a public form. Needs the token, not the database."""
        _check_token(request)
        allowed, wait = limiters[body.action].hit(body.ip)
        return ok({"allowed": allowed, "retryAfter": wait})

    def ok(data: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(data, status_code=status, headers={"cache-control": "no-store"})

    # ---- accounts ---------------------------------------------------------------------------------

    @router.post("/users/lookup")
    async def lookup(body: Lookup, store: DashboardStore = Depends(authorize)):
        return ok(await store.find_by_email(body.email.strip().lower()))

    @router.post("/users")
    async def create_user(body: NewUser, store: DashboardStore = Depends(authorize)):
        user = await store.create_user(body.email.strip().lower(), body.passwordHash, body.adminInvite, body.verified)
        if user is None:
            raise _error(409, "email already registered")
        return ok(user, 201)

    @router.get("/users")
    async def list_users(store: DashboardStore = Depends(authorize)):
        return ok(await store.list_users())

    @router.get("/users/{user_id}")
    async def active_user(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        user = await store.find_active_by_id(user_id)
        if user is None:
            raise _error(404, "no such active user")
        return ok(user)

    @router.post("/users/{user_id}/eval-sampling")
    async def set_eval_sampling(
        user_id: Annotated[str, Field(pattern=USER_ID)], body: EvalSampling, store: DashboardStore = Depends(authorize)
    ):
        if not await store.set_eval_sampling(user_id, body.enabled):
            raise _error(404, "no such active user")
        return ok({"evalSampling": body.enabled})

    @router.get("/users/{user_id}/usage")
    async def user_usage(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        used = await store.user_usage(user_id)
        return ok({
            "dailyRequests": {"used": used["day_req"], "limit": settings.user_daily_requests},
            "dailyTokens": {"used": used["day_tok"], "limit": settings.user_daily_tokens},
            "requests30d": {"used": used["window_req"], "limit": settings.user_monthly_requests},
        })

    @router.get("/users/{user_id}/export")
    async def export_user(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        data = await store.export_user(user_id)
        if data is None:
            raise _error(404, "no such user")
        return ok(data)

    @router.delete("/users/{user_id}")
    async def delete_user(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        counts = await store.delete_user(user_id)
        if counts is None:
            raise _error(404, "no such user")
        return ok({"deleted": counts})

    @router.post("/users/{user_id}/login-failure")
    async def login_failure(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        await store.record_failure(user_id)
        return ok({"ok": True})

    @router.post("/users/{user_id}/login-success")
    async def login_success(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        await store.record_success(user_id)
        return ok({"ok": True})

    @router.post("/users/{user_id}/disabled")
    async def set_disabled(user_id: Annotated[str, Field(pattern=USER_ID)], body: Disabled, store: DashboardStore = Depends(authorize)):
        if not await store.set_disabled(user_id, body.disabled):
            raise _error(404, "no such user, or the user is an admin")
        return ok({"ok": True})

    @router.get("/users/{user_id}/password-hash")
    async def password_hash(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        value = await store.password_hash_of(user_id)
        if value is None:
            raise _error(404, "no such user")
        return ok({"passwordHash": value})

    @router.post("/users/{user_id}/password")
    async def change_password(user_id: Annotated[str, Field(pattern=USER_ID)], body: PasswordHash, store: DashboardStore = Depends(authorize)):
        if not await store.change_password(user_id, body.passwordHash):
            raise _error(404, "no such user")
        return ok({"ok": True})

    # ---- emailed links ----------------------------------------------------------------------------

    @router.post("/users/{user_id}/tokens")
    async def issue_token(user_id: Annotated[str, Field(pattern=USER_ID)], body: IssueToken, store: DashboardStore = Depends(authorize)):
        if not await store.issue_token(user_id, body.purpose, body.tokenHash):
            raise _error(429, "too many links requested; try again later")
        return ok({"ok": True}, 201)

    @router.post("/tokens/usable")
    async def token_usable(body: TokenCheck, store: DashboardStore = Depends(authorize)):
        return ok({"usable": await store.token_usable(body.purpose, body.tokenHash)})

    @router.post("/tokens/verify-email")
    async def verify_email(body: TokenOnly, store: DashboardStore = Depends(authorize)):
        return ok({"ok": await store.verify_email(body.tokenHash)})

    @router.post("/tokens/reset-password")
    async def reset_password(body: ResetPassword, store: DashboardStore = Depends(authorize)):
        return ok({"ok": await store.reset_password(body.tokenHash, body.passwordHash)})

    # ---- API keys ---------------------------------------------------------------------------------

    @router.get("/users/{user_id}/keys")
    async def list_keys(user_id: Annotated[str, Field(pattern=USER_ID)], store: DashboardStore = Depends(authorize)):
        return ok(await store.list_keys(user_id))

    @router.post("/users/{user_id}/keys")
    async def create_key(user_id: Annotated[str, Field(pattern=USER_ID)], body: NewKey, store: DashboardStore = Depends(authorize)):
        rpm = body.rpm if body.rpm is not None else min(settings.key_default_rpm, settings.key_max_rpm)
        if rpm > settings.key_max_rpm:
            raise _error(400, f"Rate limit must be 1-{settings.key_max_rpm} requests per minute")
        created = await store.create_key(
            user_id, body.name, body.expiresDays, sorted(set(body.models)), rpm, settings.key_max_per_user
        )
        if created == "unknown_user":
            raise _error(404, "no such active user")
        if created == "unverified":
            raise _error(403, "Confirm your email address first.")
        if created == "limit":
            raise _error(409, f"You can have at most {settings.key_max_per_user} active keys. Revoke one first.")
        return ok(created, 201)

    @router.post("/users/{user_id}/keys/{key_id}/revoke")
    async def revoke_key(
        user_id: Annotated[str, Field(pattern=USER_ID)], key_id: Annotated[str, Field(pattern=KEY_ID)], store: DashboardStore = Depends(authorize)
    ):
        if not await store.revoke_key(user_id, key_id):
            raise _error(404, "no such key")
        return ok({"ok": True})

    @router.get("/key-limits")
    async def key_limits(store: DashboardStore = Depends(authorize)):
        return ok({
            "maxPerUser": settings.key_max_per_user,
            "defaultRpm": min(settings.key_default_rpm, settings.key_max_rpm),
            "maxRpm": settings.key_max_rpm,
        })

    # ---- routing policy registry --------------------------------------------------------------------

    @router.get("/policies")
    async def list_policies(reg: PolicyRegistry = Depends(registry), limit: Annotated[int, Query(ge=1, le=500)] = 100):
        return ok(await reg.list(limit))

    @router.get("/policies/active")
    async def active_policy(reg: PolicyRegistry = Depends(registry)):
        found = await reg.active()
        if found is None:
            raise _error(404, "no active policy")
        return ok(found)

    @router.get("/policies/file")
    async def policy_file_status(request: Request, reg: PolicyRegistry = Depends(registry)):
        """Does the policy file shipped with this deploy differ from the active version?"""
        ps = request.app.state.rt.policy_store
        found = await reg.active()
        if found is None:
            return ok({"differs": False, "activeVersion": None, "canAdopt": False})
        active = Policy.model_validate(found["body"])
        same = fingerprint(active) == fingerprint(ps.file_policy)
        return ok({"differs": not same, "activeVersion": found["version"], "activeSource": found.get("createdBy"),
                   "canAdopt": not same, **diff_policies(active, ps.file_policy)})

    @router.post("/policies/file/adopt")
    async def adopt_policy_file(request: Request, body: Adopt | None = None, reg: PolicyRegistry = Depends(registry)):
        """Publish the policy file as the new active version. Refused while a rollout is in progress."""
        rt = request.app.state.rt
        found = await reg.active()
        if found is None:
            raise _error(404, "no active policy")
        if fingerprint(Policy.model_validate(found["body"])) == fingerprint(rt.policy_store.file_policy):
            raise _error(409, "the policy file already matches the active version")
        cp = rt.control_plane
        if cp is not None and await cp.store.get_state("rollout"):
            raise _error(409, "a rollout is in progress; finish or roll it back first")
        who = (body.by if body and body.by else "admin")
        try:
            version = await rt.policy_store.adopt_file(found["version"], who)
        except Exception:
            raise _error(409, "the active policy changed meanwhile; reload and try again") from None
        if cp is not None:
            await cp.ctx.extras["loop"].event(version, "file_adopted", f"policy file adopted over version {found['version']}", who)
        return ok(await reg.get(version, False), 201)

    @router.get("/policies/{version}")
    async def get_policy(version: Version, reg: PolicyRegistry = Depends(registry), body: bool = True):
        found = await reg.get(version, body)
        if found is None:
            raise _error(404, "no such policy version")
        return ok(found)

    @router.post("/policies")
    async def create_policy(body: NewPolicy, reg: PolicyRegistry = Depends(registry)):
        try:
            policy = Policy.model_validate(body.policy)
        except ValidationError as e:
            first = e.errors()[0]
            raise _error(422, f"invalid policy: {'.'.join(str(p) for p in first['loc'])}: {first['msg']}") from None
        unknown = sorted({m.provider for m in policy.models} - set(policy.providers))
        if not policy.models or unknown:
            raise _error(422, "invalid policy: needs at least one model, each with a provider listed in `providers`"
                         + (f" (unknown: {', '.join(unknown)})" if unknown else ""))
        return ok(await reg.create(policy, activate=body.activate, notes=body.notes, external_refs=body.externalRefs), 201)

    @router.patch("/policies/{version}")
    async def update_policy(version: Version, body: PolicyMeta, reg: PolicyRegistry = Depends(registry)):
        updated = await reg.update_meta(
            version, notes=body.notes, set_notes="notes" in body.model_fields_set, external_refs=body.externalRefs
        )
        if updated is None:
            raise _error(404, "no such policy version")
        return ok(updated)

    @router.post("/policies/{version}/activate")
    async def activate_policy(version: Version, reg: PolicyRegistry = Depends(registry)):
        if await reg.activate(version) == "not_found":
            raise _error(404, "no such policy version")
        return ok(await reg.get(version, False))

    @router.delete("/policies/{version}")
    async def delete_policy(version: Version, reg: PolicyRegistry = Depends(registry)):
        outcome = await reg.delete(version)
        if outcome == "not_found":
            raise _error(404, "no such policy version")
        if outcome == "not_deletable":
            raise _error(409, "only drafts can be deleted; a published version stays for the audit trail")
        return ok({"ok": True})

    # ---- evaluation (control plane read models) --------------------------------------------------

    def _cp(request: Request) -> Any:
        cp = request.app.state.rt.control_plane
        if cp is None:
            raise _error(503, "the control plane is not running (it needs the Postgres sink)")
        return cp

    @router.get("/health/circuits")
    async def health_circuits(request: Request):
        """Per-provider and per-model circuit state of this gateway instance, for the Models page. Needs the token but
        not the database."""
        _check_token(request)
        return ok(request.app.state.rt.deps.health.snapshot())

    @router.get("/evaluation/quality")
    async def evaluation_quality(request: Request, _: DashboardStore = Depends(authorize)):
        cp = _cp(request)
        policy = await request.app.state.rt.policy_store.get()
        return ok(await reports.quality_report(cp.store, policy))

    @router.get("/evaluation/regret")
    async def evaluation_regret(request: Request, _: DashboardStore = Depends(authorize)):
        return ok(await reports.regret_report(_cp(request).store))

    @router.get("/evaluation/status")
    async def evaluation_status(request: Request, _: DashboardStore = Depends(authorize)):
        cp = _cp(request)
        return ok({**await cp.status(), "selfMonitor": await cp.store.get_state("self_monitor")})

    @router.get("/flags")
    async def get_flags(request: Request):
        """The runtime kill switches and the names they can be pointed at. Needs the token, not the database."""
        _check_token(request)
        rt = request.app.state.rt
        policy = await rt.policy_store.get()
        flags = await rt.deps.flags.current(force=True)
        return ok({**flags.to_json(), "providers": sorted(policy.providers), "models": [{"id": m.id, "provider": m.provider} for m in policy.models],
                   "shared": getattr(rt.sink, "pool", None) is not None})

    @router.put("/flags")
    async def put_flags(request: Request, body: FlagPatch):
        _check_token(request)
        rt = request.app.state.rt
        policy = await rt.policy_store.get()
        if body.disabledProviders is not None and (bad := sorted(set(body.disabledProviders) - set(policy.providers))):
            raise _error(422, f"unknown provider: {', '.join(bad)}")
        if body.disabledModels is not None and (bad := sorted(set(body.disabledModels) - {m.id for m in policy.models})):
            raise _error(422, f"unknown model: {', '.join(bad)}")
        actor = clean_actor((request.headers.get("x-dashboard-actor") or "").encode())
        patch: dict[str, Any] = {}
        for src, dst in (("disabledProviders", "disabled_providers"), ("disabledModels", "disabled_models"),
                         ("canaryOff", "canary_off"), ("controlPlanePaused", "control_plane_paused"), ("note", "note")):
            if (val := getattr(body, src)) is not None:
                patch[dst] = val
        if not patch:
            raise _error(422, "nothing to change")
        before = await rt.deps.flags.current(force=True)
        flags = await rt.deps.flags.update(patch, actor, datetime.now(UTC).isoformat())
        try:  # the audit row says who and when; this one says what the switches were before and after
            await rt.sink.write_logs([LogEvent(
                source="dashboard", kind="flags_changed", severity="warn", message=f"{actor} changed the runtime flags",
                tags={"actor": actor}, payload={"before": before.to_json(), "after": flags.to_json()})])
        except Exception:
            log.exception("could not record the flag change")
        return ok(flags.to_json())

    @router.post("/evaluation/run")
    async def evaluation_run(request: Request, _: DashboardStore = Depends(authorize)):
        """Run one control-plane tick now. Returns at once; poll /evaluation/status."""
        cp = _cp(request)
        if await cp.paused():
            raise _error(409, "the control plane is paused (see the runtime flags)")
        if await cp.store.lease_holder() is not None:
            raise _error(409, "a run is already in progress")
        rt = request.app.state.rt
        task = asyncio.create_task(cp.tick("dashboard"))
        rt.tasks.add(task)  # keep a reference so the run is not garbage-collected mid-flight
        task.add_done_callback(rt.tasks.discard)
        return ok({"started": True}, 202)

    @router.get("/evaluation/label-queue")
    async def label_queue(request: Request, limit: Annotated[int, Query(ge=1, le=50)] = 10, _: DashboardStore = Depends(authorize)):
        return ok(await _cp(request).store.label_queue(limit))

    @router.post("/evaluation/labels")
    async def add_label(request: Request, body: LabelBody, _: DashboardStore = Depends(authorize)):
        if not await _cp(request).store.add_label(span_id=body.spanId, task_type=body.taskType, rater=body.rater,
                                                  score=body.score, note=body.note):
            raise _error(404, "no such span")
        return ok({"ok": True}, 201)

    def _loop(request: Request) -> Any:
        return _cp(request).ctx.extras["loop"]

    @router.get("/evaluation/proposals")
    async def proposals(request: Request, _: DashboardStore = Depends(authorize)):
        cp = _cp(request)
        return ok({
            "proposals": (await cp.store.get_state("proposals") or {"items": []})["items"],
            "rollout": await cp.store.get_state("rollout"),
            "events": list(reversed((await cp.store.get_state("policy_events") or {"events": []})["events"]))[:50],
        })

    async def _decision(request: Request, version: int, action: str, body: Decision | None) -> JSONResponse:
        loop = _loop(request)
        if action == "approve":
            out = await loop.approve(version, "admin")
        elif action == "reject":
            out = await loop.reject(version, "admin")
        elif action == "promote":
            out = await loop.promote(version, "admin")
        else:
            out = await loop.rollback(version, "admin", (body.reason if body else None) or "rolled back by a person")
        if out != "ok":
            raise _error(409, out)
        return ok({"ok": True})

    @router.post("/evaluation/proposals/{version}/{action}")
    async def decide_proposal(
        request: Request, version: Version, action: Literal["approve", "reject", "promote", "rollback"],
        body: Decision | None = None, _: DashboardStore = Depends(authorize),
    ):
        return await _decision(request, version, action, body)

    @router.get("/usage/keys")
    async def usage_keys(request: Request, store: DashboardStore = Depends(authorize), hours: Hours = 24, user: Scope = None):
        return ok(await store.key_usage(hours, user))

    # ---- analytics and logs -----------------------------------------------------------------------

    @router.get("/analytics")
    async def analytics(store: DashboardStore = Depends(authorize), hours: Hours = 24, user: Scope = None):
        return ok(await store.analytics(hours, user))

    @router.post("/logs/search")
    async def search_logs(body: LogQuery, store: DashboardStore = Depends(authorize)):
        return ok(await store.search_logs(body.filter.as_dict(), body.user, body.limit))

    @router.post("/logs/count")
    async def count_logs(body: LogQuery, store: DashboardStore = Depends(authorize)):
        return ok({"count": await store.count_logs(body.filter.as_dict(), body.user, 10_000)})

    @router.post("/logs/facets")
    async def log_facets(body: LogQuery, store: DashboardStore = Depends(authorize)):
        return ok(await store.log_facets(body.filter.as_dict(), body.user))

    @router.get("/runs/{run_id}")
    async def get_run(run_id: Annotated[str, Field(min_length=1, max_length=100)], store: DashboardStore = Depends(authorize), user: Scope = None):
        return ok(await store.get_run(run_id, user))

    @router.get("/exports/spans")
    async def export_spans(store: DashboardStore = Depends(authorize), hours: Hours = 24, user: Scope = None):
        return ok(await store.export_spans(hours, user))

    return router
