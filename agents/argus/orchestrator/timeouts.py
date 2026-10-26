import asyncio
import contextlib

from argus.orchestrator.incidents import IncidentManager
from argus.shared.logging import get_logger

log = get_logger(__name__)


async def run_timeouts(manager: IncidentManager, tick_sec: float, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            expired = await manager.expire()
            if expired:
                log.info("timeouts_applied", count=expired)
            await manager.refresh_state_gauge()
        except Exception:
            log.error("timeout_tick_failed", exc_info=True)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=tick_sec)
