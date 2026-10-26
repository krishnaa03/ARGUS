from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from argus.remediator.runbooks import RunbookLibrary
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

    @asynccontextmanager
    async def transaction(self):
        yield FakeConn()

    @asynccontextmanager
    async def connection(self):
        yield FakeConn()

    async def claim_message(self, conn, msg_id, agent) -> bool:
        self.claimed.append((str(msg_id), agent))
        return self.claim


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


class FakeProposals:
    def __init__(self, proposal: dict | None = None) -> None:
        self.proposal = proposal

    async def for_incident(self, conn, incident_id):
        return self.proposal


class FakeExecutions:
    def __init__(self) -> None:
        self.rows: dict[str, dict] = {}

    async def upsert(self, conn, **kwargs) -> None:
        row = dict(kwargs)
        row["id"] = kwargs["execution_id"]
        self.rows[str(kwargs["execution_id"])] = row

    async def for_incident(self, conn, incident_id):
        return [r for r in self.rows.values() if r["incident_id"] == incident_id]


class FakeRuntime:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.restarted: list[str] = []

    async def restart(self, container: str) -> None:
        if self.fail:
            raise RuntimeError("docker unavailable")
        self.restarted.append(container)

    async def state(self, container: str) -> str:
        return "running"


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_proposal(target: str = "orders", runbook_id: str = "clear_fault", cause: str = "cpu_spike") -> dict:
    return {
        "id": uuid4(),
        "incident_id": None,
        "diagnosis_id": uuid4(),
        "target": target,
        "cause_class": cause,
        "runbook_id": runbook_id,
        "confidence": 0.9,
        "blast_radius": 0.33,
        "impacted": ["api-gateway", "orders"],
        "decision": "approve",
        "created_at": NOW - timedelta(seconds=10),
    }


@pytest.fixture
def topology() -> Topology:
    return Topology.load(REPO_ROOT / "infra" / "topology.yaml")


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None)


@pytest.fixture
def runbooks() -> RunbookLibrary:
    return RunbookLibrary.load()


@pytest.fixture
async def http():
    async with httpx.AsyncClient() as client:
        yield client
