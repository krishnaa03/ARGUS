import asyncio
from datetime import datetime
from typing import Any

import httpx

from argus.observer.detector import Sample
from argus.shared.logging import get_logger
from argus.shared.models import Signal
from argus.shared.topology import Topology

log = get_logger(__name__)
LOKI_TIMEOUT_SEC = 4.0


def error_count_query(service: str) -> str:
    return f'sum(count_over_time({{service="{service}"}} | json | level="error" [1m]))'


class LogsProbe:
    name = "logs"

    def __init__(self, client: httpx.AsyncClient, loki_url: str, topology: Topology) -> None:
        self._client = client
        self._base = loki_url.rstrip("/")
        self._topology = topology

    async def run(self, now: datetime) -> list[Sample]:
        names = self._topology.service_names
        counts = await asyncio.gather(*(self._count(name) for name in names), return_exceptions=True)
        samples: list[Sample] = []
        for name, count in zip(names, counts, strict=True):
            if isinstance(count, BaseException):
                log.warning("logs_probe_failed", service=name, error=str(count))
                continue
            samples.append(Sample(name, Signal.log_errors, count, now))
        return samples

    async def _count(self, service: str) -> float:
        response = await self._client.get(
            f"{self._base}/loki/api/v1/query",
            params={"query": error_count_query(service)},
            timeout=LOKI_TIMEOUT_SEC,
        )
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        if body.get("status") != "success":
            msg = f"loki query failed: {body}"
            raise RuntimeError(msg)
        total = 0.0
        for item in body.get("data", {}).get("result", []):
            raw = item.get("value", [None, None])[1]
            try:
                total += float(raw)
            except (TypeError, ValueError):
                continue
        return total
