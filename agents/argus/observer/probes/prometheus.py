import math
from typing import Any

import httpx

from argus.shared.logging import get_logger

log = get_logger(__name__)


class PrometheusClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, timeout: float = 4.0) -> None:
        self._client = client
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    async def query(self, promql: str) -> list[tuple[dict[str, str], float]]:
        response = await self._client.get(f"{self._base}/api/v1/query", params={"query": promql}, timeout=self._timeout)
        response.raise_for_status()
        body: dict[str, Any] = response.json()
        if body.get("status") != "success":
            msg = f"prometheus query failed: {body.get('error', 'unknown')}"
            raise RuntimeError(msg)
        results: list[tuple[dict[str, str], float]] = []
        for item in body.get("data", {}).get("result", []):
            raw = item.get("value", [None, None])[1]
            try:
                value = float(raw)
            except (TypeError, ValueError):
                continue
            if math.isnan(value) or math.isinf(value):
                continue
            results.append((dict(item.get("metric", {})), value))
        return results

    async def scalar(self, promql: str) -> float | None:
        results = await self.query(promql)
        return results[0][1] if results else None

    async def by_label(self, promql: str, label: str) -> dict[str, float]:
        return {metric[label]: value for metric, value in await self.query(promql) if label in metric}
