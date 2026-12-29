"""Keep the per-provider daily call count in step with the stored records (ticket #29).

A provider's daily cap (`rpd_limit`) is shared by every instance and survives restarts, so the count comes from the
stored attempt records. This process adds the calls it started since the last read. Only runs when a policy gives some
provider a daily cap and the sink can answer.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

log = logging.getLogger("gateway.provider_usage")

INTERVAL_S = 30.0


async def refresh_once(deps: Any, sink: Any) -> bool:
    """One read. False when nothing needed reading (no daily caps, or the sink cannot say)."""
    read = getattr(sink, "provider_calls_since", None)
    if read is None:
        return False
    policy = await deps.policy_store.get()
    if not any(getattr(spec, "rpd_limit", None) for spec in policy.providers.values()):
        return False
    now = datetime.now(UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    counts = await read(day_start)
    deps.load.set_stored_today(counts, day_start.date().isoformat())
    return True


async def run_refresh(deps: Any, sink: Any, interval_s: float = INTERVAL_S) -> None:
    while True:
        try:
            await refresh_once(deps, sink)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("could not read provider usage; keeping the last numbers", exc_info=True)
        await asyncio.sleep(interval_s)
