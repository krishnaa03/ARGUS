from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from argus.dashboard.api import Repos, create_app
from argus.dashboard.ws import Hub
from argus.shared.models import IncidentEventRecord, IncidentRecord, State
from argus.shared.settings import Settings
from argus.shared.topology import Topology

REPO_ROOT = Path(__file__).resolve().parents[3]
NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


class FakeConn:
    pass


class FakeDb:
    def __init__(self, ping: bool = True) -> None:
        self.ping_ok = ping
        self.beats = [{"agent": "observer", "healthy": True, "last_seen": NOW}]

    @asynccontextmanager
    async def connection(self):
        yield FakeConn()

    @asynccontextmanager
    async def transaction(self):
        yield FakeConn()

    async def ping(self) -> bool:
        return self.ping_ok

    async def heartbeats(self):
        return self.beats


class FakeBus:
    def __init__(self, connected: bool = True) -> None:
        self.connected = connected
        self.published: list[tuple[str, object]] = []
        self.subscriptions: dict[str, object] = {}

    async def publish(self, subject, message) -> None:
        self.published.append((subject, message))

    def subscribe(self, subject, model, handler, *, name=None) -> None:
        self.subscriptions[subject] = handler

    def start_heartbeat(self, interval_sec: float = 10.0, healthy=None) -> None:
        return None


def make_incident(state: State = State.proposed) -> IncidentRecord:
    return IncidentRecord(
        id=uuid4(),
        service="orders",
        root_service="orders",
        state=state,
        severity="sev2",
        outcome=None,
        opened_at=NOW - timedelta(seconds=40),
        updated_at=NOW,
        closed_at=None,
        deadline_at=NOW + timedelta(seconds=20),
        cause_class="cpu_spike",
        runbook_id="clear_fault",
        confidence=0.7,
        needs_human=True,
        fast_path=False,
        diagnosis_mode="heuristic",
    )


class FakeIncidents:
    def __init__(self, records: list[IncidentRecord]) -> None:
        self.records = {r.id: r for r in records}

    async def get(self, conn, incident_id, *, for_update=False):
        return self.records.get(incident_id)

    async def list(self, conn, *, state=None, limit=100, since=None):
        rows = [r for r in self.records.values() if state is None or r.state is state]
        return rows[:limit]

    async def events(self, conn, incident_id):
        return [
            IncidentEventRecord(
                id=1,
                incident_id=incident_id,
                from_state=None,
                to_state=State.detected,
                by_agent="orchestrator",
                at=NOW,
                payload={},
            ),
        ]


class FakeListRepo:
    def __init__(self, rows=None) -> None:
        self.rows = rows or []

    async def for_incident(self, conn, incident_id):
        return list(self.rows)


class FakeProposals:
    def __init__(self, proposal=None) -> None:
        self.proposal = proposal

    async def for_incident(self, conn, incident_id):
        return self.proposal

    async def pending(self, conn):
        return [self.proposal] if self.proposal else []


class FakeStats:
    async def summary(self, conn, *, since=None):
        return {
            "by_state": {"closed": 3, "proposed": 1},
            "by_outcome": {"resolved": 3},
            "mttd_sec": 6.5,
            "mttr_sec": 40.0,
            "incidents": 4,
            "runbooks": [],
            "since": NOW,
        }


def make_repos(incidents, proposal=None):
    repos = Repos.__new__(Repos)
    repos.incidents = FakeIncidents(incidents)
    repos.anomalies = FakeListRepo([{"id": uuid4(), "signal": "cpu_rate", "detected_at": NOW}])
    repos.diagnoses = FakeListRepo([])
    repos.proposals = FakeProposals(proposal)
    repos.executions = FakeListRepo([])
    repos.stats = FakeStats()
    return repos


@pytest.fixture
def topology() -> Topology:
    return Topology.load(REPO_ROOT / "infra" / "topology.yaml")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(_env_file=None, postmortem_dir=tmp_path)


@pytest.fixture
def incident() -> IncidentRecord:
    return make_incident()


@pytest.fixture
def proposal(incident) -> dict:
    return {
        "id": uuid4(),
        "incident_id": incident.id,
        "target": "orders",
        "cause_class": "cpu_spike",
        "runbook_id": "clear_fault",
        "confidence": 0.7,
        "blast_radius": 0.33,
        "impacted": ["api-gateway", "orders"],
        "decision": "needs_human",
        "reason": "low_confidence: confidence 0.70 below 0.85",
        "created_at": NOW,
        "state": "proposed",
        "incident_service": "orders",
        "severity": "sev2",
    }


@pytest.fixture
def bus() -> FakeBus:
    return FakeBus()


@pytest.fixture
def app(topology, settings, incident, proposal, bus):
    return create_app(FakeDb(), bus, topology, settings, repos=make_repos([incident], proposal), hub=Hub())
