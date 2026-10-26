from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from argus.shared.models import IncidentRecord, State
from argus.shared.settings import Settings
from argus.shared.topology import Topology

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


class FakeConn:
    pass


class FakeDb:
    def __init__(self, claim: bool = True) -> None:
        self.claim = claim
        self.claimed: list[tuple[str, str]] = []
        self.commits = 0

    @asynccontextmanager
    async def transaction(self):
        yield FakeConn()
        self.commits += 1

    @asynccontextmanager
    async def connection(self):
        yield FakeConn()

    async def claim_message(self, conn, msg_id, agent) -> bool:
        self.claimed.append((str(msg_id), agent))
        return self.claim

    async def ping(self) -> bool:
        return True

    async def heartbeats(self):
        return []


class FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, object]] = []
        self.subscriptions: list[tuple[str, type, object]] = []
        self.connected = True

    async def publish(self, subject, message) -> None:
        self.published.append((subject, message))

    def subscribe(self, subject, model, handler, *, name=None) -> None:
        self.subscriptions.append((subject, model, handler))

    def start_heartbeat(self, interval_sec: float = 10.0, healthy=None) -> None:
        return None


class FakeIncidents:
    def __init__(self, records: dict | None = None) -> None:
        self.records = records or {}

    async def get(self, conn, incident_id, *, for_update=False):
        return self.records.get(incident_id)


class FakeProposals:
    def __init__(self) -> None:
        self.decisions: list[dict] = []

    async def decide(self, conn, **kwargs) -> None:
        self.decisions.append(kwargs)


class FakeExecutions:
    def __init__(self, recent: int = 0, last: datetime | None = None) -> None:
        self.recent = recent
        self.last = last

    async def actions_on_target_since(self, conn, target, since) -> int:
        return self.recent

    async def last_action_on_target(self, conn, target):
        return self.last


def make_incident(service: str = "orders", state: State = State.proposed) -> IncidentRecord:
    return IncidentRecord(
        id=uuid4(),
        service=service,
        root_service=service,
        state=state,
        severity=None,
        outcome=None,
        opened_at=NOW - timedelta(seconds=30),
        updated_at=NOW,
        closed_at=None,
        deadline_at=NOW + timedelta(seconds=20),
        cause_class=None,
        runbook_id=None,
        confidence=None,
        needs_human=False,
        fast_path=False,
        diagnosis_mode=None,
    )


@pytest.fixture
def topology() -> Topology:
    return Topology.load(REPO_ROOT / "infra" / "topology.yaml")


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)
