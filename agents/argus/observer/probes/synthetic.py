import time
from datetime import datetime

import httpx

from argus.observer.detector import Sample
from argus.shared.logging import get_logger
from argus.shared.models import Signal

log = get_logger(__name__)
SYNTHETIC_TIMEOUT_SEC = 3.0
SYNTHETIC_ORDER = {"sku": "sku-001", "qty": 1}


class SyntheticProbe:
    name = "synthetic"

    def __init__(self, client: httpx.AsyncClient, gateway_url: str, gateway_service: str) -> None:
        self._client = client
        self._base = gateway_url.rstrip("/")
        self._service = gateway_service

    async def run(self, now: datetime) -> list[Sample]:
        started = time.perf_counter()
        try:
            created = await self._client.post(
                f"{self._base}/orders", json=SYNTHETIC_ORDER, timeout=SYNTHETIC_TIMEOUT_SEC
            )
            if created.status_code >= 300:
                return [self._failure(now)]
            order_id = created.json().get("id")
            if not order_id:
                return [self._failure(now)]
            fetched = await self._client.get(f"{self._base}/orders/{order_id}", timeout=SYNTHETIC_TIMEOUT_SEC)
            if fetched.status_code >= 300:
                return [self._failure(now)]
        except (httpx.HTTPError, ValueError) as exc:
            log.debug("synthetic_probe_error", error=str(exc))
            return [self._failure(now)]
        return [Sample(self._service, Signal.synthetic, time.perf_counter() - started, now)]

    def _failure(self, now: datetime) -> Sample:
        return Sample(self._service, Signal.synthetic, 1.0, now, failed=True)
