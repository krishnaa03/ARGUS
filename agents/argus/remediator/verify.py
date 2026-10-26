import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from argus.shared.logging import get_logger
from argus.shared.settings import Settings
from argus.shared.topology import Topology

from .runbooks import Runbook

log = get_logger(__name__)
VERIFY_BUDGET_SEC = 20.0
QUERY_MARGIN_SEC = 4.0
Sleeper = Callable[[float], Awaitable[None]]


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


@dataclass(frozen=True)
class VerifyResult:
    ok: bool
    reason: str
    probes_ok: int
    error_rate: float | None
    elapsed_sec: float
    detail: dict[str, Any] = field(default_factory=dict)


def plan_probes(runbook: Runbook, settings: Settings) -> tuple[int, float]:
    probes = max(1, min(runbook.verify.probes, settings.verify_probes))
    interval = min(runbook.verify.interval_sec, settings.verify_probe_interval_sec)
    if probes > 1:
        interval = min(interval, (VERIFY_BUDGET_SEC - QUERY_MARGIN_SEC) / (probes - 1))
    return probes, max(0.0, interval)


class Verifier:
    def __init__(
        self,
        topology: Topology,
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        sleep: Sleeper = _default_sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.topology = topology
        self.settings = settings
        self.http = http
        self.sleep = sleep
        self.clock = clock

    async def verify(self, runbook: Runbook, target: str) -> VerifyResult:
        started = self.clock()
        if target not in self.topology.services:
            return VerifyResult(False, f"{target} is not a service", 0, None, 0.0)
        probes, interval = plan_probes(runbook, self.settings)
        healthy = 0
        for index in range(probes):
            if not await self._probe_health(target):
                return VerifyResult(False, "health_probe_failed", healthy, None, self.clock() - started)
            healthy += 1
            if index < probes - 1:
                await self.sleep(interval)
            if self.clock() - started > VERIFY_BUDGET_SEC:
                return VerifyResult(False, "verify_budget_exceeded", healthy, None, self.clock() - started)
        error_rate = await self._error_rate(target)
        threshold = runbook.verify.require_error_rate_below
        elapsed = self.clock() - started
        if error_rate is None:
            return VerifyResult(False, "error_rate_unavailable", healthy, None, elapsed)
        if error_rate >= threshold:
            return VerifyResult(
                False, "error_rate_above_threshold", healthy, error_rate, elapsed, {"threshold": threshold}
            )
        return VerifyResult(True, "healthy", healthy, error_rate, elapsed, {"threshold": threshold})

    async def _probe_health(self, target: str) -> bool:
        url = f"{self.topology.services[target].url}/healthz"
        try:
            response = await self.http.get(url, timeout=2.0)
        except httpx.HTTPError:
            return False
        return response.status_code == httpx.codes.OK

    async def _error_rate(self, target: str) -> float | None:
        query = (
            f'sum(rate(http_requests_total{{service="{target}",status=~"5.."}}[1m])) / '
            f'clamp_min(sum(rate(http_requests_total{{service="{target}"}}[1m])), 1e-9)'
        )
        url = f"{self.settings.prometheus_url.rstrip('/')}/api/v1/query"
        try:
            response = await self.http.get(url, params={"query": query}, timeout=5.0)
            response.raise_for_status()
            body = response.json()
        except (httpx.HTTPError, ValueError):
            log.warning("prometheus_query_failed", target=target, exc_info=True)
            return None
        results = body.get("data", {}).get("result", [])
        if not results:
            return 0.0
        try:
            return float(results[0]["value"][1])
        except (KeyError, IndexError, TypeError, ValueError):
            return None
