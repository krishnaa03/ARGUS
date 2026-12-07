import asyncio
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from argus.shared.bus import Bus, Subjects
from argus.shared.db import Db
from argus.shared.logging import get_logger
from argus.shared.models import Heartbeat, IncidentClosed, Transition

log = get_logger(__name__)
SEND_TIMEOUT_SEC = 1.0


class Hub:
    def __init__(self) -> None:
        self._sockets: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    @property
    def size(self) -> int:
        return len(self._sockets)

    async def connect(self, socket: WebSocket) -> None:
        await socket.accept()
        async with self._lock:
            self._sockets.add(socket)

    async def disconnect(self, socket: WebSocket) -> None:
        async with self._lock:
            self._sockets.discard(socket)

    async def broadcast(self, payload: dict[str, Any]) -> int:
        async with self._lock:
            targets = list(self._sockets)
        dropped: list[WebSocket] = []
        for socket in targets:
            try:
                await asyncio.wait_for(socket.send_json(payload), timeout=SEND_TIMEOUT_SEC)
            except Exception:
                dropped.append(socket)
        if dropped:
            async with self._lock:
                for socket in dropped:
                    self._sockets.discard(socket)
            log.info("ws_dropped", count=len(dropped))
        return len(targets) - len(dropped)

    async def serve(self, socket: WebSocket) -> None:
        await self.connect(socket)
        try:
            while True:
                await socket.receive_text()
        except WebSocketDisconnect:
            pass
        except Exception:
            log.debug("ws_closed_abnormally", exc_info=True)
        finally:
            await self.disconnect(socket)


def attach_bus(bus: Bus, hub: Hub, db: Db | None = None) -> None:
    async def on_transition(msg: Transition) -> None:
        await hub.broadcast({"type": "transition", "data": msg.model_dump(mode="json")})

    async def on_closed(msg: IncidentClosed) -> None:
        await hub.broadcast({"type": "closed", "data": msg.model_dump(mode="json")})

    bus.subscribe(Subjects.INCIDENT_TRANSITION, Transition, on_transition, name="transition")
    bus.subscribe(Subjects.INCIDENT_CLOSED, IncidentClosed, on_closed, name="closed")
    if db is None:
        return

    async def on_heartbeat(msg: Heartbeat) -> None:
        await db.upsert_heartbeat(msg.agent, msg.healthy, msg.at)

    bus.subscribe(Subjects.AGENT_HEARTBEAT, Heartbeat, on_heartbeat, name="heartbeat")
