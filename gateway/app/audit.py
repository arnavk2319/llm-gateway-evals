"""Audit log for admin actions (ticket #33): who did what, when.

The dashboard authenticates the person and passes their address in `x-dashboard-actor`; the gateway trusts that header
only because the request carries the dashboard token. A successful state-changing call on an audited route becomes a
`log_events` row (source "dashboard", kind "admin_action"). Retention never deletes these. Nothing from request
bodies is recorded: only the route, the target ids in the path and the outcome.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .events import LogEvent

log = logging.getLogger("gateway.audit")

KIND = "admin_action"
_ID = r"[A-Za-z0-9_.:-]{1,100}"
# (method, path pattern) -> action name. Reads, form limits, login bookkeeping and token flows are not audited.
ROUTES: list[tuple[str, re.Pattern[str], str]] = [
    (m, re.compile(rf"^/dashboard/v1{p}$"), name)
    for m, p, name in [
        ("DELETE", rf"/users/(?P<user>{_ID})", "user.delete"),
        ("POST", rf"/users/(?P<user>{_ID})/disabled", "user.set_disabled"),
        ("POST", rf"/users/(?P<user>{_ID})/keys", "key.create"),
        ("POST", rf"/users/(?P<user>{_ID})/keys/(?P<key>{_ID})/revoke", "key.revoke"),
        ("POST", r"/policies/file/adopt", "policy.adopt_file"),
        ("POST", r"/policies", "policy.publish"),
        ("PATCH", rf"/policies/(?P<version>{_ID})", "policy.edit_meta"),
        ("POST", rf"/policies/(?P<version>{_ID})/activate", "policy.activate"),
        ("DELETE", rf"/policies/(?P<version>{_ID})", "policy.delete"),
        ("PUT", r"/flags", "flags.update"),
        ("POST", r"/evaluation/run", "evaluation.run"),
        ("POST", r"/evaluation/labels", "evaluation.label"),
        ("POST", rf"/evaluation/proposals/(?P<version>{_ID})/(?P<decision>{_ID})", "proposal.decide"),
    ]
]


def classify(method: str, path: str) -> tuple[str, dict[str, str]] | None:
    for m, rx, name in ROUTES:
        if m == method:
            hit = rx.match(path)
            if hit:
                return name, {k: v for k, v in hit.groupdict().items() if v}
    return None


def clean_actor(raw: bytes | None) -> str:
    text = (raw or b"").decode("utf-8", "ignore").strip()
    return re.sub(r"[^\w@.+\-]", "?", text)[:120] or "unknown"


class AuditMiddleware:
    """Pure ASGI, so a streaming or slow response is never buffered."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        found = classify(scope["method"], scope["path"]) if scope["type"] == "http" else None
        if found is None:
            await self.app(scope, receive, send)
            return
        status = 0

        async def capture(message: dict[str, Any]) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = int(message["status"])
            await send(message)

        await self.app(scope, receive, capture)
        if 0 < status < 400:
            headers = dict(scope.get("headers") or [])
            await self._record(scope, found[0], found[1], clean_actor(headers.get(b"x-dashboard-actor")), status)

    @staticmethod
    async def _record(scope: dict[str, Any], action: str, target: dict[str, str], actor: str, status: int) -> None:
        try:
            sink = scope["app"].state.rt.sink
            await sink.write_logs([LogEvent(
                source="dashboard", kind=KIND, severity="info", message=f"{actor} {action}",
                tags={"action": action, "actor": actor, **target}, payload={"method": scope["method"], "path": scope["path"], "status": status},
            )])
        except Exception:  # an audit failure must never fail the action itself, but it must be visible
            log.exception("could not write the audit record for %s by %s", action, actor)
