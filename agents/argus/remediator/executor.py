import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from argus.shared.logging import get_logger
from argus.shared.settings import Settings
from argus.shared.topology import Topology

from .runbooks import ActionType, Runbook
from .runtime import ContainerRuntime

log = get_logger(__name__)
HEALTH_WAIT_SEC = 20.0
HEALTH_POLL_SEC = 1.0
Sleeper = Callable[[float], Awaitable[None]]


class ExecutionError(Exception):
    pass


async def _default_sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


class Executor:
    def __init__(
        self,
        topology: Topology,
        settings: Settings,
        http: httpx.AsyncClient,
        runtime: ContainerRuntime,
        *,
        sleep: Sleeper = _default_sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.topology = topology
        self.settings = settings
        self.http = http
        self.runtime = runtime
        self.sleep = sleep
        self.clock = clock

    async def execute(self, runbook: Runbook, target: str) -> dict[str, Any]:
        kind = runbook.action.type
        if kind is ActionType.noop:
            return {"action": str(kind)}
        if target not in self.topology.services:
            raise ExecutionError(f"{target} is not a remediable service")
        if kind is ActionType.docker_restart:
            return await self._docker_restart(target)
        if kind is ActionType.admin_clear_fault:
            return await self._admin_clear_fault(target)
        return await self._toxiproxy_reset(target, runbook.action.proxy)

    async def _docker_restart(self, target: str) -> dict[str, Any]:
        container = self.topology.container_of(target)
        try:
            await self.runtime.restart(container)
        except Exception as exc:
            raise ExecutionError(f"docker restart of {container} failed: {exc}") from exc
        waited = await self._wait_healthy(target)
        return {"action": "docker_restart", "container": container, "healthy_after_sec": waited}

    async def _wait_healthy(self, target: str) -> float:
        url = f"{self.topology.services[target].url}/healthz"
        started = self.clock()
        while True:
            try:
                response = await self.http.get(url, timeout=2.0)
                if response.status_code == httpx.codes.OK:
                    return round(self.clock() - started, 3)
            except httpx.HTTPError:
                pass
            if self.clock() - started >= HEALTH_WAIT_SEC:
                raise ExecutionError(f"{target} did not become healthy within {HEALTH_WAIT_SEC:.0f}s")
            await self.sleep(HEALTH_POLL_SEC)

    async def _admin_clear_fault(self, target: str) -> dict[str, Any]:
        url = f"{self.topology.services[target].admin_url}/admin/fault"
        headers = {"Authorization": f"Bearer {self.settings.admin_token.get_secret_value()}"}
        try:
            response = await self.http.delete(url, headers=headers, timeout=5.0)
        except httpx.HTTPError as exc:
            raise ExecutionError(f"admin clear on {target} failed: {exc}") from exc
        if response.status_code >= httpx.codes.BAD_REQUEST and response.status_code != httpx.codes.NOT_FOUND:
            raise ExecutionError(f"admin clear on {target} returned {response.status_code}")
        return {"action": "admin_clear_fault", "status": response.status_code}

    def _proxies_for(self, target: str, proxy: str | None) -> list[str]:
        if proxy and proxy != "auto":
            return [proxy]
        node = self.topology.services[target]
        names = list(node.downstream_proxies.values())
        if node.datastore_proxy and node.datastore_proxy not in names:
            names.append(node.datastore_proxy)
        return names

    async def _toxiproxy_reset(self, target: str, proxy: str | None) -> dict[str, Any]:
        base = self.topology.toxiproxy_url.rstrip("/")
        removed: dict[str, list[str]] = {}
        for name in self._proxies_for(target, proxy):
            try:
                listing = await self.http.get(f"{base}/proxies/{name}/toxics", timeout=5.0)
                listing.raise_for_status()
                toxics = [str(t["name"]) for t in listing.json()]
                for toxic in toxics:
                    deletion = await self.http.delete(f"{base}/proxies/{name}/toxics/{toxic}", timeout=5.0)
                    if deletion.status_code not in (httpx.codes.NO_CONTENT, httpx.codes.OK, httpx.codes.NOT_FOUND):
                        raise ExecutionError(f"deleting toxic {toxic} on {name} returned {deletion.status_code}")
            except httpx.HTTPError as exc:
                raise ExecutionError(f"toxiproxy reset on {name} failed: {exc}") from exc
            removed[name] = toxics
        return {"action": "toxiproxy_reset", "removed": removed}
