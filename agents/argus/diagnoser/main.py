import asyncio
import functools
import time

import httpx
from prometheus_client import Counter, Histogram, start_http_server

from argus.diagnoser.debate import DebateEngine
from argus.diagnoser.evidence import EvidenceBuilder, docker_container_state
from argus.diagnoser.heuristic import HeuristicDiagnoser
from argus.diagnoser.hypotheses import HypothesisGenerator
from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import Db, DiagnosisRepo, RunbookStatsRepo
from argus.shared.llm import build_llm
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import State, Transition
from argus.shared.settings import Settings, get_settings
from argus.shared.topology import Topology

AGENT = "diagnoser"
log = get_logger(__name__)

DIAGNOSIS_DURATION = Histogram(
    "argus_diagnoser_duration_seconds",
    "Wall time from diagnosing transition to published diagnosis",
    ["mode"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 20, 30),
)
LLM_CALLS = Counter("argus_diagnoser_llm_calls_total", "LLM calls by role and result", ["role", "result"])
FAST_PATH = Counter("argus_diagnoser_fast_path_total", "Diagnoses resolved through the memory fast path")


class DiagnoserAgent:
    def __init__(self, settings: Settings, bus: Bus, db: Db, http: httpx.AsyncClient) -> None:
        self.settings = settings
        self.bus = bus
        self.db = db
        self.topology = Topology.load(settings.topology_path)
        self.diagnoses = DiagnosisRepo(db)
        self.stats = RunbookStatsRepo(db)
        llm = build_llm(settings)
        self.generator = HypothesisGenerator(settings, self.topology, llm, HeuristicDiagnoser())
        self.engine = DebateEngine(settings, self.topology, self.generator, stats=self._stats_lookup)
        self.builder = EvidenceBuilder(
            settings,
            self.topology,
            db,
            http=http,
            bus=bus,
            container_state=functools.partial(docker_container_state, docker_host=settings.docker_host),
        )
        log.info("diagnoser_mode", llm=llm.name if llm else "heuristic", memory=settings.argus_memory_enabled)

    async def _stats_lookup(self, runbook_id: str, service: str) -> tuple[int, int]:
        async with self.db.connection() as conn:
            return await self.stats.get(conn, runbook_id, service)

    async def on_transition(self, msg: Transition) -> None:
        if msg.to_state is not State.diagnosing:
            return
        started = time.monotonic()
        evidence = await self.builder.build(msg.incident_id, msg.service)
        before = len(self.generator.llm_calls)
        diagnosis = await self.engine.run(evidence, incident_id=msg.incident_id, started=started)
        for role, result in self.generator.llm_calls[before:]:
            LLM_CALLS.labels(role=role, result=result).inc()
        if diagnosis.mode == "fast_path":
            FAST_PATH.inc()
        async with self.db.transaction() as conn:
            if not await self.db.claim_message(conn, msg.msg_id, AGENT):
                return
            await self.diagnoses.insert(conn, diagnosis)
        await self.bus.publish(Subjects.INCIDENT_DIAGNOSIS, diagnosis)
        DIAGNOSIS_DURATION.labels(mode=diagnosis.mode).observe(diagnosis.duration_ms / 1000)
        log.info(
            "diagnosis_published",
            mode=diagnosis.mode,
            cause_class=diagnosis.cause_class,
            cause_service=diagnosis.cause_service,
            confidence=diagnosis.confidence,
            duration_ms=diagnosis.duration_ms,
        )


async def _main(bus: Bus) -> None:
    settings = get_settings()
    db = Db.from_settings(settings)
    await db.migrate()
    if settings.metrics_port:
        start_http_server(settings.metrics_port)
    async with httpx.AsyncClient() as http:
        agent = DiagnoserAgent(settings, bus, db, http)
        bus.subscribe(Subjects.INCIDENT_TRANSITION, Transition, agent.on_transition, name="transitions")
        bus.start_heartbeat(healthy=bus_healthy(bus))
        try:
            await asyncio.Event().wait()
        finally:
            await db.close()


def bus_healthy(bus: Bus) -> "functools.partial[bool]":
    return functools.partial(lambda b: b.connected, bus)


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    asyncio.run(run_agent(AGENT, _main, settings=settings))


if __name__ == "__main__":
    run()
