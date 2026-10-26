import asyncio
from collections.abc import Callable
from datetime import datetime

from prometheus_client import Counter, start_http_server

from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import Db, ExecutionRepo, IncidentRepo, ProposalRepo
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import Decision, Proposal, SafetyDecision, State, utcnow
from argus.shared.settings import Settings, get_settings
from argus.shared.topology import Topology

from . import blast_radius, policy
from .limits import check_limits

AGENT = "safety"
log = get_logger(__name__)
DECISIONS = Counter("argus_safety_decisions_total", "Safety decisions by outcome", ["decision", "reason"])


class SafetyAgent:
    def __init__(
        self,
        bus: Bus,
        db: Db,
        topology: Topology,
        settings: Settings,
        *,
        incidents: IncidentRepo | None = None,
        proposals: ProposalRepo | None = None,
        executions: ExecutionRepo | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.bus = bus
        self.db = db
        self.topology = topology
        self.settings = settings
        self.incidents = incidents or IncidentRepo(db)
        self.proposals = proposals or ProposalRepo(db)
        self.executions = executions or ExecutionRepo(db)
        self.clock = clock

    async def handle_proposal(self, msg: Proposal) -> None:
        decision: SafetyDecision | None = None
        async with self.db.transaction() as conn:
            if not await self.db.claim_message(conn, msg.msg_id, AGENT):
                return
            incident = await self.incidents.get(conn, msg.incident_id)
            if incident is None or incident.state is not State.proposed:
                log.warning(
                    "proposal_ignored",
                    incident_id=str(msg.incident_id),
                    state=str(incident.state) if incident else None,
                )
                return
            radius = blast_radius.compute(self.topology, msg.target)
            verdict = policy.evaluate(
                self.topology,
                target=msg.target,
                runbook_id=msg.runbook_id,
                confidence=msg.confidence,
                radius=radius.radius,
            )
            now = self.clock()
            if verdict.decision is Decision.approve:
                limited = await check_limits(self.executions, conn, target=msg.target, now=now, settings=self.settings)
                if limited is not None:
                    verdict = limited
            await self.proposals.decide(
                conn,
                incident_id=msg.incident_id,
                decision=verdict.decision,
                reason=verdict.text,
                decided_by=AGENT,
                blast_radius=radius.radius,
                impacted=radius.impacted,
                decided_at=now,
            )
            decision = SafetyDecision(
                source_agent=AGENT,
                at=now,
                incident_id=msg.incident_id,
                decision=verdict.decision,
                reason=verdict.text,
                blast_radius=radius.radius,
                impacted=list(radius.impacted),
                decided_by=AGENT,
            )
        await self.bus.publish(Subjects.INCIDENT_DECISION, decision)
        DECISIONS.labels(decision=str(verdict.decision), reason=verdict.code).inc()
        log.info(
            "proposal_decided",
            incident_id=str(msg.incident_id),
            target=msg.target,
            runbook=msg.runbook_id,
            decision=str(verdict.decision),
            code=verdict.code,
            blast_radius=radius.radius,
        )

    async def serve(self) -> None:
        self.bus.subscribe(Subjects.INCIDENT_PROPOSAL, Proposal, self.handle_proposal, name="proposal")
        self.bus.start_heartbeat()
        log.info("safety_ready", max_actions_per_hour=self.settings.safety_max_actions_per_hour)
        await asyncio.Event().wait()


async def _main(bus: Bus) -> None:
    settings = get_settings()
    db = Db.from_settings(settings)
    try:
        await db.migrate()
        topology = Topology.load(settings.topology_path)
        if settings.metrics_port:
            start_http_server(settings.metrics_port)
        await SafetyAgent(bus, db, topology, settings).serve()
    finally:
        await db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    asyncio.run(run_agent(AGENT, _main, settings=settings))
