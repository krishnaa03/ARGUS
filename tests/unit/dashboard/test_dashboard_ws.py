import asyncio
from uuid import uuid4

from fastapi.testclient import TestClient

from argus.dashboard.ws import Hub, attach_bus
from argus.shared.bus import Subjects
from argus.shared.models import IncidentClosed, Outcome, State, Transition

from .conftest import NOW, FakeBus


class RecordingSocket:
    def __init__(self, fail: bool = False, slow: bool = False) -> None:
        self.fail = fail
        self.slow = slow
        self.sent: list[dict] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def send_json(self, payload) -> None:
        if self.slow:
            await asyncio.sleep(5)
        if self.fail:
            raise RuntimeError("closed")
        self.sent.append(payload)


async def test_broadcast_drops_failed_and_slow_sockets(monkeypatch):
    import argus.dashboard.ws as ws

    monkeypatch.setattr(ws, "SEND_TIMEOUT_SEC", 0.01)
    hub = Hub()
    good, bad, slow = RecordingSocket(), RecordingSocket(fail=True), RecordingSocket(slow=True)
    for socket in (good, bad, slow):
        await hub.connect(socket)
    assert hub.size == 3
    delivered = await hub.broadcast({"type": "ping"})
    assert delivered == 1
    assert good.sent == [{"type": "ping"}]
    assert hub.size == 1


async def test_attach_bus_fans_out_transitions_and_closed():
    bus = FakeBus()
    hub = Hub()
    socket = RecordingSocket()
    await hub.connect(socket)
    attach_bus(bus, hub)
    assert set(bus.subscriptions) == {Subjects.INCIDENT_TRANSITION, Subjects.INCIDENT_CLOSED}
    incident_id = uuid4()
    await bus.subscriptions[Subjects.INCIDENT_TRANSITION](
        Transition(
            source_agent="orchestrator",
            incident_id=incident_id,
            service="orders",
            from_state=State.detected,
            to_state=State.triaged,
            by_agent="orchestrator",
        )
    )
    await bus.subscriptions[Subjects.INCIDENT_CLOSED](
        IncidentClosed(
            source_agent="orchestrator",
            incident_id=incident_id,
            service="orders",
            root_service="orders",
            outcome=Outcome.resolved,
            severity=None,
            cause_class=None,
            runbook_id=None,
            opened_at=NOW,
            closed_at=NOW,
        )
    )
    assert [m["type"] for m in socket.sent] == ["transition", "closed"]
    assert socket.sent[0]["data"]["incident_id"] == str(incident_id)
    assert socket.sent[1]["data"]["outcome"] == "resolved"


def test_websocket_endpoint_registers_and_receives(app):
    hub: Hub = app.state.hub
    with TestClient(app) as client, client.websocket_connect("/ws") as socket:
        assert hub.size == 1
        asyncio.run(hub.broadcast({"type": "transition", "data": {"x": 1}}))
        assert socket.receive_json() == {"type": "transition", "data": {"x": 1}}
    assert hub.size == 0
