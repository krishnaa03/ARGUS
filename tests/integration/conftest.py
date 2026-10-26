import asyncio
import contextlib
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
import respx
from sqlalchemy import text
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.waiting_utils import wait_for_logs

from argus.diagnoser.main import DiagnoserAgent
from argus.learner.main import LearnerAgent
from argus.learner.memory import IncidentMemory
from argus.orchestrator.incidents import IncidentManager
from argus.orchestrator.timeouts import run_timeouts
from argus.remediator.executor import Executor
from argus.remediator.main import RemediatorAgent
from argus.remediator.runbooks import RunbookLibrary
from argus.remediator.verify import Verifier
from argus.safety.main import SafetyAgent
from argus.shared.bus import STREAMS, Bus, Subjects
from argus.shared.db import AnomalyRepo, Db, IncidentRepo, ProposalRepo
from argus.shared.embeddings import FakeEmbedder, cosine
from argus.shared.models import (
    Anomaly,
    Diagnosis,
    Execution,
    IncidentClosed,
    Proposal,
    SafetyDecision,
    Signal,
    Transition,
)
from argus.shared.settings import Settings
from argus.shared.topology import Topology

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
TABLES = (
    "incident_events",
    "anomalies",
    "diagnoses",
    "proposals",
    "executions",
    "processed_messages",
    "runbook_stats",
    "agent_heartbeats",
    "incidents",
)


@pytest.fixture(scope="session")
def nats_url() -> Iterator[str]:
    container = DockerContainer("nats:2.10-alpine").with_command("-js").with_exposed_ports(4222)
    with container:
        wait_for_logs(container, "Server is ready", timeout=60)
        yield f"nats://{container.get_container_host_ip()}:{container.get_exposed_port(4222)}"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:16-alpine", driver="asyncpg") as container:
        url = container.get_connection_url()
        asyncio.run(_migrate(url))
        yield url


async def _migrate(url: str) -> None:
    db = Db(url)
    try:
        await db.migrate()
    finally:
        await db.close()


@pytest.fixture
def settings(nats_url: str, database_url: str, tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        nats_url=nats_url,
        database_url=database_url,
        llm_provider="heuristic",
        embeddings_provider="fake",
        chroma_path=tmp_path / "chroma",
        topology_path=ROOT / "infra" / "topology.local.yaml",
        postmortem_dir=tmp_path / "postmortems",
        prometheus_url="http://prom.test",
        loki_url="http://loki.test",
        verify_probes=1,
        verify_probe_interval_sec=0.01,
        orchestrator_tick_sec=0.2,
        proposed_human_timeout_sec=600,
        metrics_port=0,
    )


@pytest.fixture
def topology(settings: Settings) -> Topology:
    return Topology.load(settings.topology_path)


@pytest.fixture
async def db(settings: Settings) -> AsyncIterator[Db]:
    instance = Db(settings.database_url)
    async with instance.transaction() as conn:
        await conn.execute(text(f"TRUNCATE {', '.join(TABLES)} CASCADE"))
    try:
        yield instance
    finally:
        await instance.close()


class BusPool:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.buses: list[Bus] = []
        self.tasks: list[asyncio.Task[Any]] = []

    async def bus(self, agent: str) -> Bus:
        bus = Bus(agent, self.settings)
        await bus.connect()
        self.buses.append(bus)
        return bus

    def task(self, coro: Awaitable[Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.ensure_future(coro)
        task.set_name(name)
        self.tasks.append(task)
        return task

    async def stop_bus(self, bus: Bus) -> None:
        if bus in self.buses:
            self.buses.remove(bus)
        await bus.close()

    async def close(self) -> None:
        for task in self.tasks:
            task.cancel()
        for task in self.tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        for bus in self.buses:
            with contextlib.suppress(Exception):
                await bus.close()
        self.buses.clear()
        self.tasks.clear()


@pytest.fixture
async def pool(settings: Settings) -> AsyncIterator[BusPool]:
    control = Bus("test-control", settings)
    await control.connect()
    for spec in STREAMS:
        consumers = await control.js.consumers_info(spec.name)
        for consumer in consumers:
            await control.js.delete_consumer(spec.name, consumer.name)
        await control.js.purge_stream(spec.name)
    instance = BusPool(settings)
    instance.buses.append(control)
    try:
        yield instance
    finally:
        await instance.close()


@pytest.fixture
def control(pool: BusPool) -> Bus:
    return pool.buses[0]


class FakeRuntime:
    def __init__(self) -> None:
        self.restarted: list[str] = []

    async def restart(self, container: str) -> None:
        self.restarted.append(container)

    async def state(self, container: str) -> str:
        return "running"


class InMemoryCollection:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[list[float], str, dict[str, str]]] = {}

    def upsert(
        self, *, ids: list[str], embeddings: list[list[float]], documents: list[str], metadatas: list[dict[str, str]]
    ) -> None:
        for key, vector, document, metadata in zip(ids, embeddings, documents, metadatas, strict=True):
            self.rows[key] = (vector, document, metadata)

    def query(self, *, query_embeddings: list[list[float]], n_results: int, include: list[str]) -> dict[str, Any]:
        del include
        vector = query_embeddings[0]
        ranked = sorted(
            ((1.0 - cosine(vector, row[0]), key, row[2]) for key, row in self.rows.items()), key=lambda r: r[0]
        )[:n_results]
        return {
            "ids": [[r[1] for r in ranked]],
            "metadatas": [[r[2] for r in ranked]],
            "distances": [[0.0 if math.isclose(r[0], 0.0, abs_tol=1e-9) else r[0] for r in ranked]],
        }

    def count(self) -> int:
        return len(self.rows)


class EvidenceStub:
    def __init__(self, fixture: str) -> None:
        self.fixture = fixture

    async def build(self, incident_id: UUID, service: str, *, now: datetime | None = None) -> Any:
        from argus.diagnoser.evidence import Evidence

        data = (ROOT / "tests" / "fixtures" / "evidence" / f"{self.fixture}.json").read_text()
        evidence = Evidence.model_validate_json(data)
        evidence.incident_id = incident_id
        evidence.service = service
        return evidence


class DiagnosisStub:
    def __init__(self, diagnosis_factory: Callable[[UUID, str], Diagnosis]) -> None:
        self.factory = diagnosis_factory

    async def run(self, evidence: Any, *, incident_id: UUID, started: float | None = None) -> Diagnosis:
        del started
        return self.factory(incident_id, evidence.service)


class Swarm:
    def __init__(self, settings: Settings, topology: Topology, db: Db, pool: BusPool, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self.topology = topology
        self.db = db
        self.pool = pool
        self.http = http
        self.runtime = FakeRuntime()
        self.memory = IncidentMemory(InMemoryCollection(), FakeEmbedder(), enabled=settings.argus_memory_enabled)
        self.orchestrator_bus: Bus | None = None
        self.orchestrator_task: asyncio.Task[Any] | None = None
        self.orchestrator_stop: asyncio.Event | None = None

    async def start_orchestrator(self) -> IncidentManager:
        bus = await self.pool.bus("orchestrator")
        manager = IncidentManager(
            self.db,
            IncidentRepo(self.db),
            AnomalyRepo(self.db),
            ProposalRepo(self.db),
            self.topology,
            self.settings,
            bus.publish,
        )
        bus.subscribe(f"{Subjects.ANOMALY_PREFIX}.>", Anomaly, manager.on_anomaly, name="anomalies")
        bus.subscribe(Subjects.INCIDENT_DIAGNOSIS, Diagnosis, manager.on_diagnosis, name="diagnosis")
        bus.subscribe(Subjects.INCIDENT_DECISION, SafetyDecision, manager.on_decision, name="decision")
        bus.subscribe(Subjects.INCIDENT_EXECUTION, Execution, manager.on_execution, name="execution")
        stop = asyncio.Event()
        self.orchestrator_bus = bus
        self.orchestrator_stop = stop
        self.orchestrator_task = self.pool.task(
            run_timeouts(manager, self.settings.orchestrator_tick_sec, stop), "orchestrator-timeouts"
        )
        return manager

    async def stop_orchestrator(self) -> None:
        if self.orchestrator_stop is not None:
            self.orchestrator_stop.set()
        if self.orchestrator_task is not None:
            self.orchestrator_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.orchestrator_task
            self.pool.tasks.remove(self.orchestrator_task)
        if self.orchestrator_bus is not None:
            await self.pool.stop_bus(self.orchestrator_bus)
        self.orchestrator_bus = None
        self.orchestrator_task = None
        self.orchestrator_stop = None

    async def start_diagnoser(
        self,
        *,
        fixture: str = "error_burst",
        diagnosis: Callable[[UUID, str], Diagnosis] | None = None,
    ) -> DiagnoserAgent:
        bus = await self.pool.bus("diagnoser")
        agent = DiagnoserAgent(self.settings, bus, self.db, self.http)
        agent.builder = EvidenceStub(fixture)
        if diagnosis is not None:
            agent.engine = DiagnosisStub(diagnosis)
        bus.subscribe(Subjects.INCIDENT_TRANSITION, Transition, agent.on_transition, name="transitions")
        return agent

    async def start_safety(self) -> SafetyAgent:
        bus = await self.pool.bus("safety")
        agent = SafetyAgent(bus, self.db, self.topology, self.settings)
        bus.subscribe(Subjects.INCIDENT_PROPOSAL, Proposal, agent.handle_proposal, name="proposal")
        return agent

    async def start_remediator(self) -> RemediatorAgent:
        bus = await self.pool.bus("remediator")
        executor = Executor(self.topology, self.settings, self.http, self.runtime)
        verifier = Verifier(self.topology, self.settings, self.http)
        agent = RemediatorAgent(bus, self.db, self.topology, self.settings, RunbookLibrary.load(), executor, verifier)
        bus.subscribe(Subjects.INCIDENT_TRANSITION, Transition, agent.handle_transition, name="transition")
        return agent

    async def start_learner(self) -> LearnerAgent:
        bus = await self.pool.bus("learner")
        agent = LearnerAgent(self.settings, bus, self.db, self.memory)
        await bus.respond(Subjects.MEMORY_QUERY, agent.answer_memory_query)
        await bus.nc.flush()
        bus.subscribe(Subjects.INCIDENT_CLOSED, IncidentClosed, agent.on_closed, name="closed")
        return agent

    async def start_all(self, **diagnoser_kwargs: Any) -> None:
        await self.start_orchestrator()
        await self.start_diagnoser(**diagnoser_kwargs)
        await self.start_safety()
        await self.start_remediator()
        await self.start_learner()


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


@pytest.fixture
def target_mocks(topology: Topology, settings: Settings) -> Iterator[respx.MockRouter]:
    with respx.mock(assert_all_called=False, assert_all_mocked=True) as router:
        for node in topology.services.values():
            router.get(f"{node.url}/healthz").respond(200, json={"status": "ok"})
            router.delete(f"{node.admin_url}/admin/fault").respond(200, json={"cleared": True})
        router.get(f"{settings.prometheus_url}/api/v1/query").respond(200, json={"data": {"result": []}})
        router.get(url__regex=rf"{topology.toxiproxy_url}/proxies/.*/toxics$").respond(200, json=[])
        yield router


@pytest.fixture
async def swarm(settings: Settings, topology: Topology, db: Db, pool: BusPool, http: httpx.AsyncClient) -> Swarm:
    return Swarm(settings, topology, db, pool, http)


def make_anomaly(service: str, *, signal: Signal = Signal.error_rate, at: datetime | None = None, **kw: Any) -> Anomaly:
    now = at or datetime.now(tz=UTC)
    base: dict[str, Any] = {
        "source_agent": "observer",
        "service": service,
        "signal": signal,
        "value": 0.45,
        "baseline": 0.0,
        "zscore": 4.2,
        "first_breach_at": now,
        "detected_at": now,
        "detail": {"threshold_kind": "absolute"},
    }
    base.update(kw)
    return Anomaly.model_validate(base)


async def wait_for(predicate: Callable[[], Awaitable[bool]], *, timeout: float = 30.0, every: float = 0.2) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        if await predicate():
            return
        if asyncio.get_running_loop().time() > deadline:
            msg = f"condition not met within {timeout}s"
            raise AssertionError(msg)
        await asyncio.sleep(every)


async def incident_rows(db: Db) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        rows = await conn.execute(text("SELECT * FROM incidents ORDER BY opened_at"))
        return [dict(r._mapping) for r in rows.all()]


async def event_rows(db: Db, incident_id: UUID) -> list[dict[str, Any]]:
    async with db.connection() as conn:
        rows = await conn.execute(
            text("SELECT * FROM incident_events WHERE incident_id = :id ORDER BY id"), {"id": incident_id}
        )
        return [dict(r._mapping) for r in rows.all()]


async def scalar(db: Db, sql: str, **params: Any) -> Any:
    async with db.connection() as conn:
        row = (await conn.execute(text(sql), params)).first()
        return row[0] if row else None


def new_id() -> UUID:
    return uuid4()
