"""/internal/control-plane: the trigger and status of the control plane (ADR 0002).

Mounted only when GATEWAY_CONTROL_PLANE_TOKEN is set (32+ characters). A Render cron job calls the tick route.
"""

from __future__ import annotations

import hmac
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..config import Settings


def build_router(settings: Settings) -> APIRouter:
    token = settings.control_plane_token or ""

    async def authorize(request: Request) -> None:
        got = request.headers.get("authorization", "")
        if not got.startswith("Bearer ") or not hmac.compare_digest(got[7:].encode(), token.encode()):
            raise HTTPException(status_code=401, detail="unauthorized")

    router = APIRouter(prefix="/internal/control-plane", dependencies=[Depends(authorize)])

    def plane(request: Request) -> Any:
        cp = request.app.state.rt.control_plane
        if cp is None:
            raise HTTPException(status_code=503, detail="the control plane needs a Postgres database")
        return cp

    @router.post("/tick")
    async def tick(request: Request, wait: Annotated[bool, Query()] = False, trigger: str = "cron"):
        cp = plane(request)
        trig = trigger if trigger in ("cron", "manual") else "cron"
        res = await (cp.tick(trig) if wait else cp.start(trig))
        # "paused" is a deliberate state, not a failure: answer 200 so the cron job does not alarm (ticket #78)
        code = 409 if res.status == "busy" else (200 if wait or res.status == "paused" else 202)
        return JSONResponse({"run_id": res.run_id, "status": res.status}, status_code=code)

    @router.get("/status")
    async def status(request: Request):
        return await plane(request).status()

    return router
