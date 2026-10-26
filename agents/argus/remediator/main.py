import asyncio
from collections.abc import Callable
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
from prometheus_client import Counter, Histogram, start_http_server

from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import Db, ExecutionRepo, ProposalRepo
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import CauseClass, Execution, ExecutionStatus, State, Transition, utcnow
from argus.shared.settings import Settings, get_settings
from argus.shared.topology import Topology

from .executor import ExecutionError, Executor
from .rollback import rollback
from .runbooks import RunbookLibrary
from .runtime import AiodockerRuntime
from .verify import Verifier

AGENT = "remediator"
log = get_logger(__name__)
ACTIONS = Counter("argus_remediator_actions_total", "Remediation actions by runbook and result", ["runbook", "result"])
VERIFY_SECONDS = Histogram(
    "argus_remediator_verify_seconds", "Wall time of verification", buckets=(1, 2, 5, 10, 15, 20, 30)
)


class RemediatorAgent:
    def __init__(
        self,
        bus: Bus,
        db: Db,
        topology: Topology,
        settings: Settings,
        runbooks: RunbookLibrary,
        executor: Executor,
        verifier: Verifier,
        *,
        proposals: ProposalRepo | None = None,
        executions: ExecutionRepo | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.bus = bus
        self.db = db
        self.topology = topology
        self.settings = settings
        self.runbooks = runbooks
        self.executor = executor
        self.verifier = verifier
        self.proposals = proposals or ProposalRepo(db)
        self.executions = executions or ExecutionRepo(db)
        self.clock = clock

    async def handle_transition(self, msg: Transition) -> None:
        if msg.to_state is State.remediating:
            await self._remediate(msg)
        elif msg.to_state is State.verifying:
            await self._verify(msg)

    async def _remediate(self, msg: Transition) -> None:
        execution_id = uuid4()
        started = self.clock()
        async with self.db.transaction() as conn:
            if not await self.db.claim_message(conn, msg.msg_id, AGENT):
                return
            proposal = await self.proposals.for_incident(conn, msg.incident_id)
            if proposal is None:
                log.error("no_proposal_for_incident", incident_id=str(msg.incident_id))
                return
            runbook_id = str(proposal["runbook_id"])
            target = str(proposal["target"])
            await self.executions.upsert(
                conn,
                execution_id=execution_id,
                incident_id=msg.incident_id,
                runbook_id=runbook_id,
                target=target,
                status=ExecutionStatus.started,
                detail={"cause_class": str(proposal["cause_class"])},
                started_at=started,
                finished_at=None,
            )
        status, detail = await self._run_action(runbook_id, target)
        detail["execution_id"] = str(execution_id)
        await self._record_and_publish(
            execution_id, msg.incident_id, runbook_id, target, status, detail, started, finished=None
        )

    async def _run_action(self, runbook_id: str, target: str) -> tuple[ExecutionStatus, dict[str, Any]]:
        try:
            runbook = self.runbooks.get(runbook_id)
            detail = await self.executor.execute(runbook, target)
        except ExecutionError as exc:
            ACTIONS.labels(runbook=runbook_id, result="failed").inc()
            log.error("action_failed", runbook=runbook_id, target=target, error=str(exc))
            return ExecutionStatus.failed, {"error": str(exc)}
        except Exception as exc:
            ACTIONS.labels(runbook=runbook_id, result="failed").inc()
            log.error("action_crashed", runbook=runbook_id, target=target, exc_info=True)
            return ExecutionStatus.failed, {"error": f"{type(exc).__name__}: {exc}"}
        ACTIONS.labels(runbook=runbook_id, result="done").inc()
        log.info("action_done", runbook=runbook_id, target=target, **detail)
        return ExecutionStatus.done, detail

    async def _verify(self, msg: Transition) -> None:
        async with self.db.transaction() as conn:
            if not await self.db.claim_message(conn, msg.msg_id, AGENT):
                return
            proposal = await self.proposals.for_incident(conn, msg.incident_id)
            rows = await self.executions.for_incident(conn, msg.incident_id)
        if proposal is None or not rows:
            log.error("nothing_to_verify", incident_id=str(msg.incident_id))
            return
        row = rows[-1]
        runbook_id = str(row["runbook_id"])
        target = str(row["target"])
        execution_id = UUID(str(row["id"]))
        started_at = row["started_at"]
        runbook = self.runbooks.get(runbook_id)
        with VERIFY_SECONDS.time():
            result = await self.verifier.verify(runbook, target)
        detail: dict[str, Any] = dict(row.get("detail") or {})
        detail.update(
            {
                "verify": {
                    "ok": result.ok,
                    "reason": result.reason,
                    "probes_ok": result.probes_ok,
                    "error_rate": result.error_rate,
                    "elapsed_sec": round(result.elapsed_sec, 3),
                    **result.detail,
                }
            }
        )
        if result.ok:
            status = ExecutionStatus.verified
            ACTIONS.labels(runbook=runbook_id, result="verified").inc()
        else:
            status = ExecutionStatus.failed
            detail.update(await rollback(runbook, target, result.reason))
            ACTIONS.labels(runbook=runbook_id, result="rolled_back").inc()
        log.info("verify_finished", runbook=runbook_id, target=target, ok=result.ok, reason=result.reason)
        await self._record_and_publish(
            execution_id, msg.incident_id, runbook_id, target, status, detail, started_at, finished=self.clock()
        )

    async def _record_and_publish(
        self,
        execution_id: UUID,
        incident_id: UUID,
        runbook_id: str,
        target: str,
        status: ExecutionStatus,
        detail: dict[str, Any],
        started_at: datetime,
        *,
        finished: datetime | None,
    ) -> None:
        finished_at = finished if finished is not None else (self.clock() if status is ExecutionStatus.failed else None)
        async with self.db.transaction() as conn:
            await self.executions.upsert(
                conn,
                execution_id=execution_id,
                incident_id=incident_id,
                runbook_id=runbook_id,
                target=target,
                status=status,
                detail=detail,
                started_at=started_at,
                finished_at=finished_at,
            )
        await self.bus.publish(
            Subjects.INCIDENT_EXECUTION,
            Execution(
                source_agent=AGENT,
                incident_id=incident_id,
                runbook_id=runbook_id,
                target=target,
                status=status,
                detail=detail,
                started_at=started_at,
                finished_at=finished_at,
            ),
        )

    async def serve(self) -> None:
        self.bus.subscribe(Subjects.INCIDENT_TRANSITION, Transition, self.handle_transition, name="transition")
        self.bus.start_heartbeat()
        log.info("remediator_ready", runbooks=self.runbooks.ids, causes=[str(c) for c in CauseClass])
        await asyncio.Event().wait()


async def _main(bus: Bus) -> None:
    settings = get_settings()
    db = Db.from_settings(settings)
    try:
        await db.migrate()
        topology = Topology.load(settings.topology_path)
        runbooks = RunbookLibrary.load(settings.runbook_dir)
        if settings.metrics_port:
            start_http_server(settings.metrics_port)
        async with httpx.AsyncClient() as http:
            executor = Executor(topology, settings, http, AiodockerRuntime(settings.docker_host))
            verifier = Verifier(topology, settings, http)
            await RemediatorAgent(bus, db, topology, settings, runbooks, executor, verifier).serve()
    finally:
        await db.close()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    asyncio.run(run_agent(AGENT, _main, settings=settings))
