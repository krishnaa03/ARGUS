import asyncio
from datetime import UTC, datetime, timedelta
from typing import Protocol

import httpx

from argus.observer.detector import Sample
from argus.shared.logging import get_logger
from argus.shared.models import Signal
from argus.shared.topology import Topology

log = get_logger(__name__)
HEALTH_TIMEOUT_SEC = 2.0
DOWN_STATES: frozenset[str] = frozenset({"exited", "dead", "missing", "created", "removing"})


class ContainerStates(Protocol):
    async def states(self, names: list[str]) -> dict[str, str]: ...


class DockerContainerStates:
    def __init__(self, docker_host: str) -> None:
        self._host = docker_host
        self._last_warning: datetime | None = None

    async def states(self, names: list[str]) -> dict[str, str]:
        import aiodocker

        result: dict[str, str] = {}
        try:
            async with aiodocker.Docker(url=self._host) as docker:
                containers = await docker.containers.list(all=True)
                found: dict[str, str] = {}
                for container in containers:
                    state = str(container["State"]).lower()
                    for raw in container["Names"]:
                        found[str(raw).lstrip("/")] = state
                for name in names:
                    result[name] = found.get(name, "missing")
        except Exception as exc:
            now = datetime.now(tz=UTC)
            if self._last_warning is None or now - self._last_warning > timedelta(seconds=60):
                self._last_warning = now
                log.warning("docker_unreachable", error=str(exc))
            return dict.fromkeys(names, "unknown")
        return result


class HealthProbe:
    name = "health"

    def __init__(self, client: httpx.AsyncClient, topology: Topology, containers: ContainerStates | None) -> None:
        self._client = client
        self._topology = topology
        self._containers = containers

    async def run(self, now: datetime) -> list[Sample]:
        names = self._topology.service_names
        health_task = asyncio.gather(*(self._check(name) for name in names))
        container_task = self._container_states(names)
        health, states = await asyncio.gather(health_task, container_task)
        samples: list[Sample] = []
        for name, ok in zip(names, health, strict=True):
            samples.append(Sample(name, Signal.health, 0.0 if ok else 1.0, now))
            state = states.get(self._topology.services[name].container, "unknown")
            if state == "unknown":
                continue
            samples.append(Sample(name, Signal.container_down, 1.0 if state in DOWN_STATES else 0.0, now))
        return samples

    async def _check(self, name: str) -> bool:
        url = f"{self._topology.services[name].url.rstrip('/')}/healthz"
        try:
            response = await self._client.get(url, timeout=HEALTH_TIMEOUT_SEC)
        except httpx.HTTPError as exc:
            log.debug("health_probe_error", service=name, error=str(exc))
            return False
        return response.status_code == 200

    async def _container_states(self, names: list[str]) -> dict[str, str]:
        if self._containers is None:
            return {}
        containers = [self._topology.services[name].container for name in names]
        try:
            return await self._containers.states(containers)
        except Exception as exc:
            log.warning("container_states_failed", error=str(exc))
            return {}
