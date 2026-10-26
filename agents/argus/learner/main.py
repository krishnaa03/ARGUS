import asyncio
import functools

from prometheus_client import Counter, start_http_server

from argus.learner import postmortem, stats
from argus.learner.memory import IncidentMemory, MemoryEntry, chroma_collection
from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import AnomalyRepo, Db, DiagnosisRepo, ExecutionRepo, IncidentRepo, RunbookStatsRepo
from argus.shared.embeddings import build_embedder
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import CauseClass, IncidentClosed, MemoryReply, Severity
from argus.shared.settings import Settings, get_settings

AGENT = "learner"
log = get_logger(__name__)

POSTMORTEMS = Counter("argus_learner_postmortems_total", "Postmortems written")
MEMORY_QUERIES = Counter("argus_memory_queries_total", "Memory queries answered", ["hit"])


class LearnerAgent:
    def __init__(self, settings: Settings, bus: Bus, db: Db, memory: IncidentMemory) -> None:
        self.settings = settings
        self.bus = bus
        self.db = db
        self.memory = memory
        self.incidents = IncidentRepo(db)
        self.anomalies = AnomalyRepo(db)
        self.diagnoses = DiagnosisRepo(db)
        self.executions = ExecutionRepo(db)
        self.runbook_stats = RunbookStatsRepo(db)

    async def on_closed(self, msg: IncidentClosed) -> None:
        async with self.db.connection() as conn:
            inputs = postmortem.PostmortemInputs(
                closed=msg,
                events=await self.incidents.events(conn, msg.incident_id),
                anomalies=await self.anomalies.for_incident(conn, msg.incident_id),
                diagnoses=await self.diagnoses.for_incident(conn, msg.incident_id),
                executions=await self.executions.for_incident(conn, msg.incident_id),
            )
        async with self.db.transaction() as conn:
            if not await self.db.claim_message(conn, msg.msg_id, AGENT):
                return
            await stats.record_outcome(self.runbook_stats, conn, msg.runbook_id, msg.service, msg.outcome)
            path = postmortem.write(inputs, self.settings.postmortem_dir)
        POSTMORTEMS.inc()
        self.memory.add(
            MemoryEntry(
                incident_id=msg.incident_id,
                summary=postmortem.summarize(inputs),
                service=msg.service,
                cause_class=msg.cause_class or CauseClass.none,
                runbook_id=msg.runbook_id or "scale_noop",
                outcome=msg.outcome,
                severity=msg.severity or Severity.sev3,
                opened_at=msg.opened_at,
                postmortem_path=str(path),
            )
        )
        log.info("postmortem_written", path=str(path), outcome=msg.outcome, memory_size=self.memory.count())

    async def answer_memory_query(self, raw: bytes) -> MemoryReply:
        reply = await self.memory.respond(raw)
        MEMORY_QUERIES.labels(hit=str(bool(reply.hits)).lower()).inc()
        return reply


async def _main(bus: Bus) -> None:
    settings = get_settings()
    db = Db.from_settings(settings)
    await db.migrate()
    if settings.metrics_port:
        start_http_server(settings.metrics_port)
    memory = IncidentMemory(
        chroma_collection(settings.chroma_path), build_embedder(settings), enabled=settings.argus_memory_enabled
    )
    agent = LearnerAgent(settings, bus, db, memory)
    await bus.respond(Subjects.MEMORY_QUERY, agent.answer_memory_query)
    bus.subscribe(Subjects.INCIDENT_CLOSED, IncidentClosed, agent.on_closed, name="closed")
    bus.start_heartbeat(healthy=functools.partial(lambda b: b.connected, bus))
    log.info("learner_ready", memory_enabled=settings.argus_memory_enabled, memory_size=memory.count())
    try:
        await asyncio.Event().wait()
    finally:
        await db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    asyncio.run(run_agent(AGENT, _main, settings=settings))


if __name__ == "__main__":
    run()
