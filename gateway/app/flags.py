"""Runtime kill switches (ticket #78): turn a provider or model off, stop the canary, pause the control plane.

The flags are one row in `control_plane_state` (key `runtime_flags`), so they need no schema change and every gateway
instance sees the same values. Each instance reads the row at most every `ttl_s` seconds and keeps serving the last
values it saw if the database is unreachable (an outage must not switch a kill switch back on or off by itself).

They are an overlay, not a policy edit: a disabled model or provider is dropped from the policy a request is routed
with, so nothing is published, no policy version changes, and switching it back is one call. "Force the active policy"
is not a flag: activating a stored version already does that and is audited (`policy.activate`).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any

from .policy import Policy

log = logging.getLogger("gateway.flags")

KEY = "runtime_flags"


@dataclass(frozen=True)
class Flags:
    disabled_providers: frozenset[str] = frozenset()
    disabled_models: frozenset[str] = frozenset()
    canary_off: bool = False
    control_plane_paused: bool = False
    note: str = ""
    updated_by: str = ""
    updated_at: str = ""

    @property
    def any_set(self) -> bool:
        return bool(self.disabled_providers or self.disabled_models or self.canary_off or self.control_plane_paused)

    def to_json(self) -> dict[str, Any]:
        return {
            "disabledProviders": sorted(self.disabled_providers), "disabledModels": sorted(self.disabled_models),
            "canaryOff": self.canary_off, "controlPlanePaused": self.control_plane_paused,
            "note": self.note, "updatedBy": self.updated_by, "updatedAt": self.updated_at,
        }

    @classmethod
    def from_stored(cls, raw: dict[str, Any] | None) -> Flags:
        raw = raw or {}
        return cls(
            disabled_providers=frozenset(str(x) for x in raw.get("disabled_providers") or []),
            disabled_models=frozenset(str(x) for x in raw.get("disabled_models") or []),
            canary_off=bool(raw.get("canary_off")), control_plane_paused=bool(raw.get("control_plane_paused")),
            note=str(raw.get("note") or "")[:200], updated_by=str(raw.get("updated_by") or "")[:120],
            updated_at=str(raw.get("updated_at") or ""),
        )

    def to_stored(self) -> dict[str, Any]:
        return {
            "disabled_providers": sorted(self.disabled_providers), "disabled_models": sorted(self.disabled_models),
            "canary_off": self.canary_off, "control_plane_paused": self.control_plane_paused,
            "note": self.note, "updated_by": self.updated_by, "updated_at": self.updated_at,
        }


@dataclass
class FlagStore:
    """Reads and writes the flags. `store` is a ControlPlaneStore (Postgres); without one the flags live in this process,
    which is what the in-memory sink and the tests use."""

    store: Any | None = None
    ttl_s: float = 5.0
    _flags: Flags = field(default_factory=Flags)
    _loaded_at: float = 0.0
    _overlay: tuple[Policy, Flags, Policy] | None = None  # (source policy, flags, result)

    @property
    def cached(self) -> Flags:
        """The last values read, without a database call (for gauges)."""
        return self._flags

    async def current(self, *, force: bool = False) -> Flags:
        if self.store is None:
            return self._flags
        now = time.monotonic()
        if not force and self._loaded_at and now - self._loaded_at < self.ttl_s:
            return self._flags
        try:
            self._flags = Flags.from_stored(await self.store.get_state(KEY))
        except Exception:
            log.exception("could not read the runtime flags; keeping the last values")
        self._loaded_at = now
        return self._flags

    async def update(self, patch: dict[str, Any], who: str, now_iso: str) -> Flags:
        """Apply the keys present in `patch` (others keep their value) and store the result. Last write wins."""
        cur = await self.current(force=True)
        data = cur.to_stored()
        for key in ("disabled_providers", "disabled_models"):
            if key in patch:
                data[key] = sorted({str(x) for x in patch[key]})
        for key in ("canary_off", "control_plane_paused"):
            if key in patch:
                data[key] = bool(patch[key])
        if "note" in patch:
            data["note"] = str(patch["note"] or "")[:200]
        data["updated_by"], data["updated_at"] = who[:120], now_iso
        new = Flags.from_stored(data)
        if self.store is not None:
            await self.store.set_state(KEY, data)
            self._loaded_at = time.monotonic()
        self._flags = new
        return new

    def overlay(self, policy: Policy, flags: Flags) -> Policy:
        """The policy with disabled models and the models of disabled providers removed. The result is cached per
        (policy object, flags) so a request does not copy the policy."""
        if not (flags.disabled_providers or flags.disabled_models):
            return policy
        if self._overlay is not None and self._overlay[0] is policy and self._overlay[1] == flags:
            return self._overlay[2]
        kept = [m for m in policy.models if m.id not in flags.disabled_models and m.provider not in flags.disabled_providers]
        out = policy.model_copy(update={"models": kept})
        self._overlay = (policy, flags, out)
        return out
