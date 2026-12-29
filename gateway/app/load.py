"""Load awareness for the router: what is in flight, how fast we are calling each provider, and how many retries we
may spend.

Everything here is in-process and synchronous (no awaits), so a check followed immediately by an acquire cannot be
interleaved with another request. The gateway runs as one process per environment; if it ever scales out, each
instance enforces its own share of a provider's limits, so set `max_concurrency` and `rpm_limit` per instance.

Three protections, from the narrowest to the widest:

- per provider: a cap on concurrent calls and on calls per minute (a provider's published limits), so one busy or
  slow source is not buried and does not drag everything else down with it;
- the whole process: a cap on requests in flight, so a flood is answered with a quick 503 and `Retry-After`
  instead of queueing until memory or latency collapses;
- retries: a budget that refills as a fraction of ordinary traffic, so when a source starts failing the fallbacks
  cannot multiply load on the next one (a retry storm).
"""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

WINDOW_S = 60.0


class Slot:
    """One in-flight call to a provider. Release it exactly once; releasing twice is harmless."""

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self.released = False

    def release(self) -> None:
        if not self.released:
            self.released = True
            self._release()


class LoadTracker:
    def __init__(self, global_cap: int = 0, clock: Callable[[], float] = time.monotonic) -> None:
        self._cap = max(0, global_cap)  # 0 means unlimited
        self._clock = clock
        self._global = 0
        self._inflight: dict[str, int] = {}
        self._calls: dict[str, deque[float]] = {}  # start times of recent calls, for the per-minute budget
        self._tokens: dict[str, deque[tuple[float, int]]] = {}  # (finish time, tokens) for the tokens-per-minute budget
        # Calls today per provider: what the stored records said at the last refresh, plus what this process started since.
        self._day = ""
        self._today: dict[str, int] = {}
        self._base: dict[str, tuple[int, int]] = {}  # provider -> (stored count, local count when it was read)
        self.shed_global = 0
        self.shed_provider: dict[str, int] = {}

    # ---- the whole process ------------------------------------------------------------------------------

    def enter(self) -> bool:
        """Admit one request, or refuse it because the process is full."""
        if self._cap and self._global >= self._cap:
            self.shed_global += 1
            return False
        self._global += 1
        return True

    def leave(self) -> None:
        self._global = max(0, self._global - 1)

    @property
    def global_inflight(self) -> int:
        return self._global

    # ---- one provider -----------------------------------------------------------------------------------

    def inflight(self, provider: str) -> int:
        return self._inflight.get(provider, 0)

    def _recent(self, provider: str, now: float) -> deque[float]:
        q = self._calls.setdefault(provider, deque())
        while q and now - q[0] >= WINDOW_S:
            q.popleft()
        return q

    def _utc_day(self) -> str:
        return datetime.now(UTC).date().isoformat()

    def _roll_day(self) -> None:
        day = self._utc_day()
        if day != self._day:
            self._day, self._today, self._base = day, {}, {}

    def calls_today(self, provider: str) -> int:
        self._roll_day()
        stored, at = self._base.get(provider, (0, 0))
        return stored + max(0, self._today.get(provider, 0) - at)

    def set_stored_today(self, counts: dict[str, int], day: str) -> None:
        """Calls per provider today according to the stored records (all instances, internal calls included)."""
        self._roll_day()
        if day != self._day:
            return
        for provider, n in counts.items():
            self._base[provider] = (n, self._today.get(provider, 0))

    def note_tokens(self, provider: str, tokens: int) -> None:
        if tokens > 0:
            self._tokens.setdefault(provider, deque()).append((self._clock(), tokens))

    def _tokens_last_minute(self, provider: str, now: float) -> int:
        q = self._tokens.get(provider)
        if not q:
            return 0
        while q and now - q[0][0] >= WINDOW_S:
            q.popleft()
        return sum(n for _, n in q)

    def has_capacity(self, provider: str, spec: Any) -> bool:
        cap = getattr(spec, "max_concurrency", None)
        if cap and self.inflight(provider) >= cap:
            return False
        rpm = getattr(spec, "rpm_limit", None)
        if rpm and len(self._recent(provider, self._clock())) >= rpm:
            return False
        rpd = getattr(spec, "rpd_limit", None)
        if rpd and self.calls_today(provider) >= rpd:
            return False
        tpm = getattr(spec, "tpm_limit", None)
        return not (tpm and self._tokens_last_minute(provider, self._clock()) >= tpm)

    def acquire(self, provider: str, spec: Any) -> Slot | None:
        """Take a slot for a call that is about to start, or None when the provider is at a limit."""
        if not self.has_capacity(provider, spec):
            return None
        self._inflight[provider] = self.inflight(provider) + 1
        self._recent(provider, self._clock()).append(self._clock())
        self._roll_day()
        self._today[provider] = self._today.get(provider, 0) + 1

        def release() -> None:
            self._inflight[provider] = max(0, self.inflight(provider) - 1)

        return Slot(release)

    def saturated(self, providers: dict[str, Any]) -> set[str]:
        return {name for name, spec in providers.items() if not self.has_capacity(name, spec)}

    def retry_after(self, provider: str, spec: Any) -> float:
        """Seconds until this provider could take another call (at least one)."""
        now = self._clock()
        wait = 1.0
        rpm = getattr(spec, "rpm_limit", None)
        if rpm:
            q = self._recent(provider, now)
            if len(q) >= rpm:
                wait = max(wait, q[0] + WINDOW_S - now)
        tpm = getattr(spec, "tpm_limit", None)
        tq = self._tokens.get(provider)
        if tpm and tq and self._tokens_last_minute(provider, now) >= tpm:
            wait = max(wait, tq[0][0] + WINDOW_S - now)
        rpd = getattr(spec, "rpd_limit", None)
        if rpd and self.calls_today(provider) >= rpd:
            tomorrow = (datetime.now(UTC) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            wait = max(wait, min(3600.0, (tomorrow - datetime.now(UTC)).total_seconds()))  # an hour at most: clients treat huge values badly
        return wait

    def load_factor(self, provider: str, spec: Any) -> float:
        """0 when idle up to 1 when full. Without a configured cap, 20 calls in flight counts as full."""
        cap = getattr(spec, "max_concurrency", None) or 20
        return min(1.0, self.inflight(provider) / cap)

    def note_shed(self, providers: set[str]) -> None:
        for p in providers:
            self.shed_provider[p] = self.shed_provider.get(p, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        now = self._clock()
        return {
            "global_inflight": self._global,
            "global_cap": self._cap or None,
            "shed_global": self.shed_global,
            "providers": {
                p: {
                    "inflight": self.inflight(p),
                    "calls_last_minute": len(self._recent(p, now)),
                    "calls_today": self.calls_today(p),
                    "tokens_last_minute": self._tokens_last_minute(p, now),
                    "shed": self.shed_provider.get(p, 0),
                }
                for p in sorted(set(self._inflight) | set(self._calls) | set(self.shed_provider) | set(self._today))
            },
        }


class RetryBudget:
    """Retries may use at most `ratio` of ordinary traffic, plus a small burst so a quiet system can still retry.

    Every request deposits `ratio` of a token (up to the burst size); every fallback or retry spends one. When it is
    empty the request fails fast instead of piling onto another provider. When a provider is down for good, the
    circuit breaker stops sending it traffic, so the budget only has to cover the few requests that find out first.
    """

    def __init__(self) -> None:
        self._tokens: float | None = None
        self.denied = 0

    def _level(self, burst: int) -> float:
        if self._tokens is None:
            self._tokens = float(burst)
        return self._tokens

    def deposit(self, ratio: float, burst: int) -> None:
        self._tokens = min(float(burst), self._level(burst) + ratio)

    def try_spend(self, burst: int) -> bool:
        level = self._level(burst)
        if level >= 1.0:
            self._tokens = level - 1.0
            return True
        self.denied += 1
        return False

    @property
    def tokens(self) -> float:
        return self._tokens or 0.0
