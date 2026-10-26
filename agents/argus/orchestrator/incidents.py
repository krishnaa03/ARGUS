from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from prometheus_client import Counter, Gauge
from sqlalchemy.ext.asyncio import AsyncConnection

from argus.orchestrator.correlator import CorrelationContext, correlate, neighbours_of, severity_for
from argus.shared import fsm
from argus.shared.bus import Subjects
from argus.shared.db import AnomalyRepo, Db, IncidentRepo, ProposalRepo, deadline_after
from argus.shared.logging import get_logger
from argus.shared.models import (
    Anomaly,
    Decision,
    Diagnosis,
    EvidenceRequest,
    Execution,
    ExecutionStatus,
    IncidentClosed,
    IncidentOpened,
    IncidentRecord,
    Message,
    Outcome,
    Proposal,
    SafetyDecision,
    Severity,
    State,
    Transition,
    utcnow,
)
from argus.shared.settings import Settings
from argus.shared.topology import Topology

log = get_logger(__name__)
AGENT = "orchestrator"
EVIDENCE_LOOKBACK = timedelta(minutes=5)

OPENED = Counter("argus_incidents_opened_total", "Incidents opened")
CLOSED = Counter("argus_incidents_closed_total", "Incidents closed", ["outcome"])
STATE_GAUGE = Gauge("argus_incident_state", "Open incidents by state", ["state"])
ILLEGAL = Counter("argus_illegal_transitions_total", "Rejected transitions", ["from_state", "to_state"])

Publisher = Callable[[str, Message], Awaitable[None]]
Clock = Callable[[], datetime]
Outgoing = list[tuple[str, Message]]


class IncidentManager:
    def __init__(
        self,
        db: Db,
        incidents: IncidentRepo,
        anomalies: AnomalyRepo,
        proposals: ProposalRepo,
        topology: Topology,
        settings: Settings,
        publish: Publisher,
        clock: Clock = utcnow,
    ) -> None:
        self._db = db
        self._incidents = incidents
        self._anomalies = anomalies
        self._proposals = proposals
        self._topology = topology
        self._settings = settings
        self._publish = publish
        self._clock = clock

    async def _flush(self, outgoing: Outgoing) -> None:
        for subject, message in outgoing:
            await self._publish(subject, message)

    async def on_anomaly(self, anomaly: Anomaly) -> None:
        outgoing: Outgoing = []
        async with self._db.transaction() as conn:
            if not await self._db.claim_message(conn, anomaly.msg_id, AGENT):
                return
            await self._handle_anomaly(conn, anomaly, outgoing)
        await self._flush(outgoing)

    async def _handle_anomaly(self, conn: AsyncConnection, anomaly: Anomaly, outgoing: Outgoing) -> None:
        now = self._clock()
        context = await self._context_for(conn, anomaly.service, now)
        decision = correlate(anomaly, context, now, window_sec=self._settings.correlation_window_sec)
        incident: IncidentRecord | None = None
        if decision.kind == "open":
            incident = await self._incidents.create(
                conn,
                service=anomaly.service,
                root_service=anomaly.service,
                opened_at=now,
                deadline_at=now + timedelta(seconds=fsm.TIMEOUT_SEC[State.detected]),
            )
        incident_id = incident.id if incident is not None else decision.incident_id
        await self._anomalies.insert(
            conn,
            anomaly_id=anomaly.msg_id,
            incident_id=incident_id if decision.kind != "ignore" else None,
            service=anomaly.service,
            signal=str(anomaly.signal),
            dependency=anomaly.dependency,
            value=anomaly.value,
            baseline=anomaly.baseline,
            zscore=anomaly.zscore,
            monotonic=anomaly.monotonic,
            first_breach_at=anomaly.first_breach_at,
            detected_at=anomaly.detected_at,
            detail=anomaly.detail,
        )
        log.info(
            "anomaly_correlated",
            service=anomaly.service,
            signal=str(anomaly.signal),
            kind=decision.kind,
            reason=decision.reason,
        )
        if incident is None:
            return
        OPENED.inc()
        outgoing.append(
            (
                Subjects.INCIDENT_OPENED,
                IncidentOpened(
                    source_agent=AGENT,
                    incident_id=incident.id,
                    service=incident.service,
                    root_service=incident.root_service,
                    anomaly_ids=[anomaly.msg_id],
                    opened_at=incident.opened_at,
                ),
            )
        )
        outgoing.append((Subjects.INCIDENT_TRANSITION, self._transition_message(incident, None, State.detected, {})))
        outgoing.append(
            (
                Subjects.INCIDENT_EVIDENCE,
                EvidenceRequest(
                    source_agent=AGENT,
                    incident_id=incident.id,
                    service=incident.service,
                    window_start=anomaly.first_breach_at - EVIDENCE_LOOKBACK,
                    window_end=now,
                ),
            )
        )
        severity = severity_for(anomaly, self._topology)
        incident = await self._transition(
            conn,
            incident,
            State.triaged,
            outgoing,
            severity=severity,
            payload={"anomaly_id": str(anomaly.msg_id), "signal": str(anomaly.signal)},
        )
        await self._transition(conn, incident, State.diagnosing, outgoing, payload={"severity": str(severity)})
        log.info("incident_opened", incident_id=str(incident.id), service=incident.service, severity=str(severity))

    async def _context_for(self, conn: AsyncConnection, service: str, now: datetime) -> CorrelationContext:
        open_here = await self._incidents.open_incident_for(conn, service)
        neighbours: list[IncidentRecord] = []
        for name in sorted(neighbours_of(self._topology, service)):
            record = await self._incidents.open_incident_for(conn, name)
            if record is not None:
                neighbours.append(record)
        grace = timedelta(seconds=self._settings.correlation_window_sec)
        closed = await self._incidents.recently_closed_for(conn, service, now - grace)
        return CorrelationContext(open_for_service=open_here, open_neighbours=neighbours, recently_closed=closed)

    async def on_diagnosis(self, diagnosis: Diagnosis) -> None:
        outgoing: Outgoing = []
        async with self._db.transaction() as conn:
            if not await self._db.claim_message(conn, diagnosis.msg_id, AGENT):
                return
            incident = await self._incidents.get(conn, diagnosis.incident_id, for_update=True)
            if not self._expect(incident, State.diagnosing, "diagnosis"):
                return
            assert incident is not None
            fields: dict[str, Any] = {
                "cause_class": str(diagnosis.cause_class),
                "cause_service": diagnosis.cause_service,
                "runbook_id": diagnosis.runbook_id,
                "confidence": diagnosis.confidence,
                "diagnosis_mode": diagnosis.mode,
                "fast_path": diagnosis.mode == "fast_path",
            }
            if diagnosis.false_positive:
                await self._close(
                    conn,
                    incident,
                    Outcome.false_positive,
                    outgoing,
                    payload={"diagnosis_id": str(diagnosis.msg_id), "mode": diagnosis.mode},
                    fields=fields,
                )
            else:
                incident = await self._transition(
                    conn,
                    incident,
                    State.proposed,
                    outgoing,
                    payload={
                        "diagnosis_id": str(diagnosis.msg_id),
                        "mode": diagnosis.mode,
                        "runbook_id": diagnosis.runbook_id,
                    },
                    fields=fields,
                )
                proposal = Proposal(
                    source_agent=AGENT,
                    incident_id=incident.id,
                    target=diagnosis.cause_service,
                    cause_class=diagnosis.cause_class,
                    runbook_id=diagnosis.runbook_id,
                    confidence=diagnosis.confidence,
                    diagnosis_id=diagnosis.msg_id,
                )
                await self._proposals.insert(
                    conn,
                    proposal_id=proposal.msg_id,
                    incident_id=incident.id,
                    diagnosis_id=diagnosis.msg_id,
                    target=proposal.target,
                    cause_class=proposal.cause_class,
                    runbook_id=proposal.runbook_id,
                    confidence=proposal.confidence,
                    created_at=self._clock(),
                )
                outgoing.append((Subjects.INCIDENT_PROPOSAL, proposal))
        await self._flush(outgoing)

    async def on_decision(self, decision: SafetyDecision) -> None:
        outgoing: Outgoing = []
        async with self._db.transaction() as conn:
            if not await self._db.claim_message(conn, decision.msg_id, AGENT):
                return
            incident = await self._incidents.get(conn, decision.incident_id, for_update=True)
            if not self._expect(incident, State.proposed, "decision"):
                return
            assert incident is not None
            now = self._clock()
            await self._proposals.decide(
                conn,
                incident_id=incident.id,
                decision=decision.decision,
                reason=decision.reason,
                decided_by=decision.decided_by,
                blast_radius=decision.blast_radius,
                impacted=decision.impacted,
                decided_at=now,
            )
            payload = {
                "decision": str(decision.decision),
                "decided_by": decision.decided_by,
                "reason": decision.reason,
                "blast_radius": decision.blast_radius,
            }
            if decision.decision is Decision.approve:
                await self._transition(conn, incident, State.remediating, outgoing, payload=payload)
            elif decision.decision is Decision.deny:
                await self._close(conn, incident, Outcome.escalated, outgoing, payload=payload)
            else:
                deadline = deadline_after(now, self._settings.proposed_human_timeout_sec)
                await self._incidents.set_fields(conn, incident.id, needs_human=True, deadline_at=deadline)
                await self._incidents.add_event(conn, incident.id, State.proposed, State.proposed, AGENT, now, payload)
                log.info("incident_needs_human", incident_id=str(incident.id), reason=decision.reason)
        await self._flush(outgoing)

    async def on_execution(self, execution: Execution) -> None:
        outgoing: Outgoing = []
        async with self._db.transaction() as conn:
            if not await self._db.claim_message(conn, execution.msg_id, AGENT):
                return
            incident = await self._incidents.get(conn, execution.incident_id, for_update=True)
            if incident is None:
                log.warning("execution_for_unknown_incident", incident_id=str(execution.incident_id))
                return
            payload = {
                "execution_id": str(execution.msg_id),
                "status": str(execution.status),
                "runbook_id": execution.runbook_id,
                "target": execution.target,
                "detail": execution.detail,
            }
            status = execution.status
            if status is ExecutionStatus.started:
                return
            if status is ExecutionStatus.done:
                if self._expect(incident, State.remediating, "execution done"):
                    await self._transition(conn, incident, State.verifying, outgoing, payload=payload)
            elif status is ExecutionStatus.verified:
                if self._expect(incident, State.verifying, "execution verified"):
                    verified_at = execution.finished_at or self._clock()
                    await self._close(
                        conn,
                        incident,
                        Outcome.resolved,
                        outgoing,
                        payload=payload,
                        fields={"verified_at": verified_at},
                    )
            elif incident.state in {State.remediating, State.verifying}:
                await self._close(conn, incident, Outcome.rolled_back, outgoing, payload=payload)
            else:
                self._reject(incident, State.closed, "execution failure")
        await self._flush(outgoing)

    async def expire(self, now: datetime | None = None) -> int:
        now = now or self._clock()
        outgoing: Outgoing = []
        expired = 0
        async with self._db.transaction() as conn:
            for incident in await self._incidents.past_deadline(conn, now):
                action = fsm.on_timeout(incident.state)
                if action is None:
                    continue
                await self._close(
                    conn,
                    incident,
                    action.outcome,
                    outgoing,
                    payload={"reason": "timeout", "state": str(incident.state), "deadline_at": incident.deadline_at},
                )
                expired += 1
                log.warning("incident_timed_out", incident_id=str(incident.id), state=str(incident.state))
        await self._flush(outgoing)
        return expired

    async def refresh_state_gauge(self) -> dict[str, int]:
        counts: dict[str, int] = {str(state): 0 for state in State if state is not State.closed}
        async with self._db.connection() as conn:
            for incident in await self._incidents.open_incidents(conn):
                counts[str(incident.state)] = counts.get(str(incident.state), 0) + 1
        for state, count in counts.items():
            STATE_GAUGE.labels(state=state).set(count)
        return counts

    def _expect(self, incident: IncidentRecord | None, state: State, what: str) -> bool:
        if incident is None:
            log.warning("message_for_unknown_incident", what=what)
            return False
        if incident.state is not state:
            self._reject(incident, state, what)
            return False
        return True

    def _reject(self, incident: IncidentRecord, to_state: State, what: str) -> None:
        ILLEGAL.labels(from_state=str(incident.state), to_state=str(to_state)).inc()
        log.error(
            "illegal_transition_rejected",
            incident_id=str(incident.id),
            state=str(incident.state),
            attempted=str(to_state),
            trigger=what,
        )

    async def _transition(
        self,
        conn: AsyncConnection,
        incident: IncidentRecord,
        to_state: State,
        outgoing: Outgoing,
        *,
        severity: Severity | None = None,
        payload: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
    ) -> IncidentRecord:
        fsm.assert_transition(incident.state, to_state)
        now = self._clock()
        deadline = deadline_after(
            now, fsm.timeout_for(to_state, human_timeout_sec=self._settings.proposed_human_timeout_sec)
        )
        changed = await self._incidents.transition(
            conn,
            incident.id,
            from_state=incident.state,
            to_state=to_state,
            by_agent=AGENT,
            at=now,
            deadline_at=deadline,
            severity=severity,
            payload=payload,
            fields=fields,
        )
        if not changed:
            raise fsm.IllegalTransitionError(incident.state, to_state)
        updated = await self._incidents.get(conn, incident.id)
        if updated is None:
            msg = f"incident {incident.id} vanished"
            raise RuntimeError(msg)
        outgoing.append(
            (Subjects.INCIDENT_TRANSITION, self._transition_message(updated, incident.state, to_state, payload or {}))
        )
        return updated

    async def _close(
        self,
        conn: AsyncConnection,
        incident: IncidentRecord,
        outcome: Outcome,
        outgoing: Outgoing,
        *,
        payload: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
    ) -> IncidentRecord:
        fsm.assert_transition(incident.state, State.closed, outcome)
        now = self._clock()
        changed = await self._incidents.transition(
            conn,
            incident.id,
            from_state=incident.state,
            to_state=State.closed,
            by_agent=AGENT,
            at=now,
            deadline_at=None,
            outcome=outcome,
            payload=payload,
            fields=fields,
        )
        if not changed:
            raise fsm.IllegalTransitionError(incident.state, State.closed, outcome)
        updated = await self._incidents.get(conn, incident.id)
        if updated is None:
            msg = f"incident {incident.id} vanished"
            raise RuntimeError(msg)
        durations = await self._incidents.durations(conn, incident.id)
        CLOSED.labels(outcome=str(outcome)).inc()
        outgoing.append(
            (
                Subjects.INCIDENT_TRANSITION,
                self._transition_message(updated, incident.state, State.closed, payload or {}),
            )
        )
        outgoing.append(
            (
                Subjects.INCIDENT_CLOSED,
                IncidentClosed(
                    source_agent=AGENT,
                    incident_id=updated.id,
                    service=updated.service,
                    root_service=updated.root_service,
                    outcome=outcome,
                    severity=updated.severity,
                    cause_class=updated.cause_class,
                    runbook_id=updated.runbook_id,
                    opened_at=updated.opened_at,
                    closed_at=updated.closed_at or now,
                    durations_sec=durations,
                    fast_path=updated.fast_path,
                    mode=updated.diagnosis_mode,
                    confidence=updated.confidence,
                ),
            )
        )
        log.info("incident_closed", incident_id=str(updated.id), outcome=str(outcome), durations=durations)
        return updated

    def _transition_message(
        self, incident: IncidentRecord, from_state: State | None, to_state: State, payload: dict[str, Any]
    ) -> Transition:
        return Transition(
            source_agent=AGENT,
            incident_id=incident.id,
            service=incident.service,
            from_state=from_state,
            to_state=to_state,
            by_agent=AGENT,
            severity=incident.severity,
            outcome=incident.outcome if to_state is State.closed else None,
            payload=payload,
        )
