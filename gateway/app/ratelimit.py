"""A small sliding-window counter, bounded in memory (ticket #28). State is per process: with more than one gateway
instance the effective limit is multiplied by the instance count until limiter state moves to shared storage (#30)."""

from __future__ import annotations

import math
import time
from collections import deque


class SlidingWindow:
    def __init__(self, limit: int, window_s: float, *, max_keys: int = 20_000, clock=time.monotonic) -> None:
        self.limit, self.window_s, self.max_keys, self._clock = limit, window_s, max_keys, clock
        self._hits: dict[str, deque[float]] = {}

    def hit(self, key: str) -> tuple[bool, int]:
        """Count one attempt for `key`. (allowed, seconds until the oldest counted attempt leaves the window)."""
        if self.limit <= 0:
            return True, 0
        now = self._clock()
        q = self._hits.get(key)
        if q is None:
            if len(self._hits) >= self.max_keys:  # bounded: drop the idle half rather than grow without limit
                for k in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window_s]:
                    del self._hits[k]
                if len(self._hits) >= self.max_keys:
                    self._hits.clear()
            q = self._hits[key] = deque()
        while q and now - q[0] >= self.window_s:
            q.popleft()
        if len(q) >= self.limit:
            return False, max(1, math.ceil(self.window_s - (now - q[0])))
        q.append(now)
        return True, 0
