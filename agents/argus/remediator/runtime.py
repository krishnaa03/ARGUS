from typing import Protocol

import aiodocker


class ContainerRuntime(Protocol):
    async def restart(self, container: str) -> None: ...

    async def state(self, container: str) -> str: ...


class AiodockerRuntime:
    def __init__(self, docker_host: str) -> None:
        self._url = docker_host

    async def restart(self, container: str) -> None:
        async with aiodocker.Docker(url=self._url) as client:
            target = await client.containers.get(container)
            await target.restart(timeout=10)

    async def state(self, container: str) -> str:
        async with aiodocker.Docker(url=self._url) as client:
            target = await client.containers.get(container)
            info = await target.show()
            return str(info.get("State", {}).get("Status", "unknown"))
