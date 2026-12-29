from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

# Failures that say "this provider (or model) is unhealthy", as opposed to a bad request.
_PROVIDER_FAILURES = frozenset({"server_error", "timeout", "connection"})
# Failures of one model, not of the provider behind it: the provider has no such model or endpoint.
_MODEL_ONLY_FAILURES = frozenset({"model_unavailable"})


@dataclass
class _State:
    failures: list[float] = field(default_factory=list)
    opened_until: float = 0.0
    tripped: bool = False  # opened and not yet confirmed healthy again
    last_event: float = 0.0  # last outcome recorded, any kind (idle detection)
    last_probe: float = 0.0
    last_probe_ok: bool | None = None
    reason: str = ""


class ProviderHealth:
    """Circuit breakers, per provider and per model (in-process; each serverless instance keeps its own).

    - N failures within a window open a circuit for `open_s` seconds. A model circuit opens sooner
      (`model_threshold`) than its provider's, so one bad model is taken out before the whole provider is.
    - An auth error (bad or revoked key) opens the provider immediately for `auth_open_s`.
    - A 404 for a model (`model_unavailable`) opens that model alone for `model_open_s`.
    - A 429 with Retry-After cools the provider down for that long (capped).
    - After the cooldown the circuit is half-open: the next failure reopens it.
    - With `trial_gated` on (set when the probe loop runs), a half-open circuit still counts as open for routing
      until a probe succeeds, so a user request is never the trial. Without a probe loop it behaves as before.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        window_s: float = 60.0,
        open_s: float = 30.0,
        auth_open_s: float = 300.0,
        max_retry_after_s: float = 60.0,
        model_threshold: int = 3,
        model_open_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = failure_threshold
        self._window = window_s
        self._open_s = open_s
        self._auth_open_s = auth_open_s
        self._max_ra = max_retry_after_s
        self._model_threshold = model_threshold
        self._model_open_s = model_open_s
        self._clock = clock
        self._state: dict[str, _State] = {}  # by provider
        self._models: dict[str, _State] = {}  # by model id
        self._model_provider: dict[str, str] = {}
        self.trial_gated = False

    # ---- recording --------------------------------------------------------------------------------------------

    def record(self, provider: str, outcome_class: str, retry_after_s: float | None = None, model: str | None = None) -> str | None:
        """Record an attempt outcome. Returns a reason string if a circuit just opened (provider's, else model's)."""
        now = self._clock()
        st = self._state.setdefault(provider, _State())
        st.last_event = now
        ms: _State | None = None
        if model:
            ms = self._models.setdefault(model, _State())
            self._model_provider[model] = provider
            ms.last_event = now

        if outcome_class == "ok":
            st.failures.clear()
            st.tripped = False
            if ms is not None:
                ms.failures.clear()
                ms.tripped = False
            return None

        if outcome_class == "auth_error":
            return self._open(st, now, self._auth_open_s, "authentication failed (bad or revoked key)", self._threshold)

        if outcome_class in _MODEL_ONLY_FAILURES:
            if ms is None:
                return None
            r = self._open(ms, now, self._model_open_s, "model not available at the provider", self._model_threshold)
            return f"model {model}: {r}" if r else None

        if outcome_class == "rate_limit" and retry_after_s:
            wait = min(retry_after_s, self._max_ra)
            return self._open(st, now, wait, f"rate limited, retry after {wait:g}s", self._threshold)

        if outcome_class in _PROVIDER_FAILURES:
            reasons: list[str] = []
            if ms is not None:
                ms.failures = [t for t in ms.failures if now - t <= self._window] + [now]
                if len(ms.failures) >= self._model_threshold:
                    r = self._open(ms, now, self._open_s, f"{len(ms.failures)} failures in {self._window:g}s", self._model_threshold)
                    if r:
                        reasons.append(f"model {model}: {r}")
            st.failures = [t for t in st.failures if now - t <= self._window] + [now]
            if len(st.failures) >= self._threshold:
                r = self._open(st, now, self._open_s, f"{len(st.failures)} failures in {self._window:g}s", self._threshold)
                if r:
                    return r
            return reasons[0] if reasons else None
        return None

    def _open(self, st: _State, now: float, seconds: float, reason: str, threshold: int) -> str | None:
        was_open = st.opened_until > now
        st.opened_until = max(st.opened_until, now + seconds)
        st.tripped = True
        st.reason = reason
        # Half-open afterwards: one more failure reopens immediately.
        st.failures = [now] * max(0, threshold - 1)
        return None if was_open else reason

    # ---- reading ----------------------------------------------------------------------------------------------

    def _is_open(self, st: _State | None, now: float) -> bool:
        return bool(st and (st.opened_until > now or (self.trial_gated and st.tripped)))

    def is_open(self, provider: str) -> bool:
        return self._is_open(self._state.get(provider), self._clock())

    def open_providers(self) -> set[str]:
        now = self._clock()
        return {p for p, st in self._state.items() if self._is_open(st, now)}

    def open_models(self) -> set[str]:
        now = self._clock()
        return {m for m, st in self._models.items() if self._is_open(st, now)}

    # ---- probes -----------------------------------------------------------------------------------------------

    def due_probes(self, *, min_gap_s: float = 10.0, idle_after_s: float = 0.0, providers: set[str] | None = None) -> list[tuple[str, str | None]]:
        """(provider, model or None) pairs worth one probe now: circuits past their cooldown that have not been
        confirmed healthy, and (when `idle_after_s` > 0) providers with no traffic for that long."""
        now = self._clock()
        due: list[tuple[str, str | None]] = []
        for m, st in self._models.items():
            if st.tripped and st.opened_until <= now and now - st.last_probe >= min_gap_s:
                due.append((self._model_provider[m], m))
        for p, st in self._state.items():
            if providers is not None and p not in providers:
                continue
            if st.tripped and st.opened_until <= now:
                if now - st.last_probe >= min_gap_s:
                    due.append((p, None))
            elif idle_after_s > 0 and not self._is_open(st, now) and now - max(st.last_event, st.last_probe) >= idle_after_s:
                due.append((p, None))
        return due

    def note_probe(self, provider: str, model: str | None, outcome_class: str, retry_after_s: float | None = None) -> str | None:
        """Record a probe result. It feeds the same breakers as real traffic, and a success closes a tripped circuit."""
        now = self._clock()
        ok = outcome_class == "ok"
        for st in ([self._models.setdefault(model, _State())] if model else []) + [self._state.setdefault(provider, _State())]:
            st.last_probe, st.last_probe_ok = now, ok
        if model:
            self._model_provider[model] = provider
        return self.record(provider, outcome_class, retry_after_s, model)

    def snapshot(self) -> dict[str, dict[str, dict[str, object]]]:
        now = self._clock()

        def view(st: _State) -> dict[str, object]:
            if st.opened_until > now:
                state = "open"
            elif st.tripped:
                state = "half_open" if not self.trial_gated else "waiting_for_probe"
            else:
                state = "closed"
            return {
                "state": state,
                "reopens_in_s": round(max(0.0, st.opened_until - now), 1),
                "reason": st.reason if st.tripped else "",
                "recent_failures": len([t for t in st.failures if now - t <= self._window]),
                "last_probe_ok": st.last_probe_ok,
                "last_probe_ago_s": round(now - st.last_probe, 1) if st.last_probe else None,
            }

        return {"providers": {p: view(s) for p, s in sorted(self._state.items())},
                "models": {m: {**view(s), "provider": self._model_provider.get(m, "")} for m, s in sorted(self._models.items())}}
