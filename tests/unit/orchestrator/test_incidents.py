from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from argus.orchestrator.incidents import IncidentManager
from argus.shared import fsm
from argus.shared.models import (
    Anomaly,
    CauseClass,
    Decision,
    Diagnosis,
    EvidenceRequest,
    Execution,
    ExecutionStatus,
    Hypothesis,
    HypothesisScore,
    IncidentClosed,
    IncidentOpened,
    Outcome,
    Proposal,
    SafetyDecision,
    Severity,
    Signal,
    State,
    Transition,
)
from tests.unit.orchestrator.fakes import Clock, FakeAnomalyRepo, FakeBus, FakeDb, FakeIncidentRepo, FakeProposalRepo

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


@pytest.fixture
def world(topology, settings):
    clock = Clock(T0)
    bus = FakeBus()
    incidents = FakeIncidentRepo()
    manager = IncidentManager(
        FakeDb(), incidents, FakeAnomalyRepo(), FakeProposalRepo(), topology, settings, bus.publish, clock
    )
    return SimpleNamespace(manager=manager, incidents=incidents, bus=bus, clock=clock)


def anomaly(service="orders", signal=Signal.error_rate, value=0.3, first=None, clock=None):
    first = first or (clock.now if clock else T0)
    return Anomaly(
        source_agent="observer",
        service=service,
        signal=signal,
        value=value,
        baseline=0.01,
        zscore=5.0,
        first_breach_at=first,
        detected_at=first + timedelta(seconds=5),
    )


def diagnosis(incident_id, *, false_positive=False, mode="heuristic", cause_service="orders"):
    hyp = Hypothesis(
        role="primary", cause_class=CauseClass.error_burst, cause_service=cause_service, runbook_id="clear_fault"
    )
    return Diagnosis(
        source_agent="diagnoser",
        incident_id=incident_id,
        service="orders",
        hypotheses=[hyp],
        scores=[HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=30)],
        winner=0,
        confidence=0.9,
        mode=mode,
        false_positive=false_positive,
        cause_class=CauseClass.error_burst,
        cause_service=cause_service,
        runbook_id="clear_fault",
        duration_ms=12,
    )


def decision(incident_id, kind, decided_by="safety"):
    return SafetyDecision(
        source_agent="safety",
        incident_id=incident_id,
        decision=kind,
        reason="policy",
        blast_radius=0.33,
        impacted=["orders", "api-gateway"],
        decided_by=decided_by,
    )


def execution(incident_id, status, finished=None):
    return Execution(
        source_agent="remediator",
        incident_id=incident_id,
        runbook_id="clear_fault",
        target="orders",
        status=status,
        started_at=T0,
        finished_at=finished,
    )


async def open_incident(world, service="orders"):
    await world.manager.on_anomaly(anomaly(service, clock=world.clock))
    return next(r for r in world.incidents.rows.values() if r.service == service)


async def drive_to(world, state: State):
    record = await open_incident(world)
    if state is State.diagnosing:
        return record
    await world.manager.on_diagnosis(diagnosis(record.id))
    if state is State.proposed:
        return world.incidents.rows[record.id]
    await world.manager.on_decision(decision(record.id, Decision.approve))
    if state is State.remediating:
        return world.incidents.rows[record.id]
    await world.manager.on_execution(execution(record.id, ExecutionStatus.done))
    return world.incidents.rows[record.id]


async def test_anomaly_opens_incident_and_reaches_diagnosing(world):
    record = await open_incident(world)
    assert record.state is State.diagnosing
    assert record.severity is Severity.sev2
    assert record.root_service == "orders"
    assert record.deadline_at == T0 + timedelta(seconds=fsm.TIMEOUT_SEC[State.diagnosing])
    assert world.bus.subjects() == [
        "argus.incident.opened",
        "argus.incident.transition",
        "argus.incident.evidence",
        "argus.incident.transition",
        "argus.incident.transition",
    ]
    transitions = world.bus.of(Transition)
    assert [(t.from_state, t.to_state) for t in transitions] == [
        (None, State.detected),
        (State.detected, State.triaged),
        (State.triaged, State.diagnosing),
    ]
    assert transitions[1].severity is Severity.sev2
    evidence = world.bus.of(EvidenceRequest)[0]
    assert evidence.window_start == T0 - timedelta(minutes=5)
    assert world.bus.of(IncidentOpened)[0].anomaly_ids
    assert world.manager._anomalies.rows[0]["incident_id"] == record.id
    assert [e.to_state for e in world.incidents.event_rows] == [State.detected, State.triaged, State.diagnosing]


async def test_second_anomaly_attaches_and_never_opens_second_incident(world):
    record = await open_incident(world)
    world.bus.published.clear()
    await world.manager.on_anomaly(anomaly("orders", Signal.latency_p95, 2.0, clock=world.clock))
    assert len(world.incidents.rows) == 1
    assert world.bus.published == []
    assert world.manager._anomalies.rows[-1]["incident_id"] == record.id


async def test_dependency_anomaly_within_window_attaches_to_root(world):
    record = await open_incident(world, "inventory")
    world.clock.advance(10)
    await world.manager.on_anomaly(anomaly("orders", clock=world.clock))
    assert len(world.incidents.rows) == 1
    assert world.manager._anomalies.rows[-1]["incident_id"] == record.id


async def test_caller_anomaly_outside_window_opens_new(world):
    await open_incident(world, "inventory")
    world.clock.advance(45)
    await world.manager.on_anomaly(anomaly("orders", clock=world.clock))
    assert len(world.incidents.rows) == 2


async def test_anomaly_right_after_close_is_ignored(world):
    record = await drive_to(world, State.verifying)
    await world.manager.on_execution(execution(record.id, ExecutionStatus.verified, finished=world.clock.now))
    world.clock.advance(3)
    await world.manager.on_anomaly(anomaly("orders", clock=world.clock))
    assert len(world.incidents.rows) == 1
    assert world.manager._anomalies.rows[-1]["incident_id"] is None


async def test_duplicate_message_is_skipped(world):
    a = anomaly(clock=world.clock)
    await world.manager.on_anomaly(a)
    await world.manager.on_anomaly(a)
    assert len(world.incidents.rows) == 1
    assert len(world.manager._anomalies.rows) == 1


async def test_diagnosis_moves_to_proposed_and_publishes_proposal(world):
    record = await open_incident(world)
    world.bus.published.clear()
    await world.manager.on_diagnosis(diagnosis(record.id, cause_service="inventory"))
    updated = world.incidents.rows[record.id]
    assert updated.state is State.proposed
    assert updated.cause_class is CauseClass.error_burst
    assert updated.runbook_id == "clear_fault"
    assert updated.confidence == 0.9
    assert updated.diagnosis_mode == "heuristic"
    assert updated.deadline_at == world.clock.now + timedelta(seconds=fsm.TIMEOUT_SEC[State.proposed])
    proposal = world.bus.of(Proposal)[0]
    assert proposal.target == "inventory"
    assert proposal.runbook_id == "clear_fault"
    assert world.manager._proposals.inserted[0]["incident_id"] == record.id
    assert world.bus.subjects() == ["argus.incident.transition", "argus.incident.proposal"]


async def test_fast_path_diagnosis_sets_flag(world):
    record = await open_incident(world)
    await world.manager.on_diagnosis(diagnosis(record.id, mode="fast_path"))
    assert world.incidents.rows[record.id].fast_path is True


async def test_false_positive_closes(world):
    record = await open_incident(world)
    world.bus.published.clear()
    await world.manager.on_diagnosis(diagnosis(record.id, false_positive=True))
    updated = world.incidents.rows[record.id]
    assert updated.state is State.closed
    assert updated.outcome is Outcome.false_positive
    closed = world.bus.of(IncidentClosed)[0]
    assert closed.outcome is Outcome.false_positive
    assert closed.mode == "heuristic"
    assert world.bus.of(Transition)[0].outcome is Outcome.false_positive


async def test_diagnosis_in_wrong_state_is_ignored(world):
    record = await drive_to(world, State.proposed)
    world.bus.published.clear()
    await world.manager.on_diagnosis(diagnosis(record.id))
    assert world.incidents.rows[record.id].state is State.proposed
    assert world.bus.published == []


async def test_approve_moves_to_remediating(world):
    record = await drive_to(world, State.proposed)
    world.bus.published.clear()
    await world.manager.on_decision(decision(record.id, Decision.approve))
    assert world.incidents.rows[record.id].state is State.remediating
    assert world.manager._proposals.decided[0]["decision"] is Decision.approve
    assert world.bus.of(Transition)[0].to_state is State.remediating


async def test_deny_closes_escalated(world):
    record = await drive_to(world, State.proposed)
    await world.manager.on_decision(decision(record.id, Decision.deny))
    assert world.incidents.rows[record.id].outcome is Outcome.escalated
    assert world.bus.of(IncidentClosed)[-1].outcome is Outcome.escalated


async def test_needs_human_waits_with_long_deadline_then_human_approves(world):
    record = await drive_to(world, State.proposed)
    world.bus.published.clear()
    await world.manager.on_decision(decision(record.id, Decision.needs_human))
    waiting = world.incidents.rows[record.id]
    assert waiting.state is State.proposed
    assert waiting.needs_human is True
    assert waiting.deadline_at == world.clock.now + timedelta(
        seconds=world.manager._settings.proposed_human_timeout_sec
    )
    assert world.bus.published == []
    await world.manager.on_decision(decision(record.id, Decision.approve, decided_by="human:krishna"))
    assert world.incidents.rows[record.id].state is State.remediating
    assert world.manager._proposals.decided[-1]["decided_by"] == "human:krishna"


async def test_decision_in_wrong_state_is_ignored(world):
    record = await open_incident(world)
    world.bus.published.clear()
    await world.manager.on_decision(decision(record.id, Decision.approve))
    assert world.incidents.rows[record.id].state is State.diagnosing
    assert world.bus.published == []


async def test_execution_done_then_verified_resolves(world):
    record = await drive_to(world, State.remediating)
    world.bus.published.clear()
    await world.manager.on_execution(execution(record.id, ExecutionStatus.started))
    assert world.incidents.rows[record.id].state is State.remediating
    await world.manager.on_execution(execution(record.id, ExecutionStatus.done))
    assert world.incidents.rows[record.id].state is State.verifying
    world.clock.advance(12)
    finished = world.clock.now
    await world.manager.on_execution(execution(record.id, ExecutionStatus.verified, finished=finished))
    updated = world.incidents.rows[record.id]
    assert updated.state is State.closed
    assert updated.outcome is Outcome.resolved
    closed = world.bus.of(IncidentClosed)[0]
    assert closed.outcome is Outcome.resolved
    assert closed.durations_sec[State.verifying] == 12.0
    assert closed.runbook_id == "clear_fault"


@pytest.mark.parametrize("status", [ExecutionStatus.failed, ExecutionStatus.rolled_back])
@pytest.mark.parametrize("from_state", [State.remediating, State.verifying])
async def test_execution_failure_closes_rolled_back(world, status, from_state):
    record = await drive_to(world, from_state)
    await world.manager.on_execution(execution(record.id, status))
    assert world.incidents.rows[record.id].outcome is Outcome.rolled_back


async def test_execution_in_diagnosing_is_ignored(world):
    record = await open_incident(world)
    world.bus.published.clear()
    await world.manager.on_execution(execution(record.id, ExecutionStatus.done))
    await world.manager.on_execution(execution(record.id, ExecutionStatus.verified))
    await world.manager.on_execution(execution(record.id, ExecutionStatus.failed))
    assert world.incidents.rows[record.id].state is State.diagnosing
    assert world.bus.published == []


async def test_verified_in_remediating_is_ignored(world):
    record = await drive_to(world, State.remediating)
    await world.manager.on_execution(execution(record.id, ExecutionStatus.verified))
    assert world.incidents.rows[record.id].state is State.remediating


async def test_execution_for_unknown_incident_is_ignored(world):
    await world.manager.on_execution(execution(uuid4(), ExecutionStatus.done))
    assert world.bus.published == []


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (State.diagnosing, Outcome.escalated),
        (State.proposed, Outcome.escalated),
        (State.remediating, Outcome.escalated),
        (State.verifying, Outcome.rolled_back),
    ],
)
async def test_timeouts_close_with_fsm_outcome(world, state, expected):
    record = await drive_to(world, state)
    assert await world.manager.expire(world.clock.now) == 0
    world.clock.advance(fsm.TIMEOUT_SEC[state] + 0.5)
    assert await world.manager.expire(world.clock.now) == 1
    updated = world.incidents.rows[record.id]
    assert updated.state is State.closed
    assert updated.outcome is expected
    assert world.incidents.event_rows[-1].payload["reason"] == "timeout"
    assert world.bus.of(IncidentClosed)[-1].outcome is expected


async def test_detected_and_triaged_timeouts(world, topology, settings):
    for state in (State.detected, State.triaged):
        record = await world.incidents.create(
            None,
            service=f"svc-{state}",
            root_service="x",
            opened_at=world.clock.now,
            deadline_at=world.clock.now + timedelta(seconds=10),
        )
        if state is State.triaged:
            await world.incidents.transition(
                None,
                record.id,
                from_state=State.detected,
                to_state=State.triaged,
                by_agent="t",
                at=world.clock.now,
                deadline_at=world.clock.now + timedelta(seconds=10),
            )
    world.clock.advance(11)
    assert await world.manager.expire(world.clock.now) == 2
    assert all(r.outcome is Outcome.escalated for r in world.incidents.rows.values())


async def test_human_timeout_is_long(world):
    record = await drive_to(world, State.proposed)
    await world.manager.on_decision(decision(record.id, Decision.needs_human))
    world.clock.advance(fsm.TIMEOUT_SEC[State.proposed] + 5)
    assert await world.manager.expire(world.clock.now) == 0
    world.clock.advance(world.manager._settings.proposed_human_timeout_sec)
    assert await world.manager.expire(world.clock.now) == 1
    assert world.incidents.rows[record.id].outcome is Outcome.escalated


async def test_state_gauge_counts_open_incidents(world):
    await open_incident(world, "orders")
    world.clock.advance(60)
    await open_incident(world, "payments")
    counts = await world.manager.refresh_state_gauge()
    assert counts["diagnosing"] == 2
    assert "closed" not in counts
