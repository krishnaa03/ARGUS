import json
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from argus.shared.bus import Bus, Subjects
from argus.shared.db import Db
from argus.shared.models import (
    CauseClass,
    Decision,
    Diagnosis,
    Hypothesis,
    HypothesisScore,
    IncidentClosed,
    SafetyDecision,
    State,
)

from .conftest import Swarm, event_rows, incident_rows, make_anomaly, scalar, wait_for

pytestmark = pytest.mark.integration

HAPPY_PATH = [
    (None, "detected"),
    ("detected", "triaged"),
    ("triaged", "diagnosing"),
    ("diagnosing", "proposed"),
    ("proposed", "remediating"),
    ("remediating", "verifying"),
    ("verifying", "closed"),
]


async def _state_is(db: Db, state: str, *, outcome: str | None = None, index: int = 0) -> bool:
    rows = await incident_rows(db)
    if len(rows) <= index:
        return False
    row = rows[index]
    return row["state"] == state and (outcome is None or row["outcome"] == outcome)


def _low_confidence(incident_id: UUID, service: str) -> Diagnosis:
    hypothesis = Hypothesis(
        role="primary",
        cause_class=CauseClass.cpu_spike,
        cause_service=service,
        explained_signals=["cpu_rate"],
        runbook_id="clear_fault",
        rationale="stubbed",
    )
    return Diagnosis(
        source_agent="diagnoser",
        incident_id=incident_id,
        service=service,
        hypotheses=[hypothesis],
        scores=[HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=0)],
        winner=0,
        confidence=0.7,
        mode="heuristic",
        cause_class=CauseClass.cpu_spike,
        cause_service=service,
        runbook_id="clear_fault",
        duration_ms=1,
    )


@pytest.mark.usefixtures("target_mocks")
async def test_pipeline_resolves(swarm: Swarm, db: Db, control: Bus) -> None:
    closed: list[IncidentClosed] = []

    async def _capture(msg: IncidentClosed) -> None:
        closed.append(msg)

    control.subscribe(Subjects.INCIDENT_CLOSED, IncidentClosed, _capture, name="capture")
    await swarm.start_all(fixture="error_burst")
    await control.publish(Subjects.anomaly("orders"), make_anomaly("orders"))

    await wait_for(lambda: _state_is(db, "closed", outcome="resolved"), timeout=45)
    rows = await incident_rows(db)
    assert len(rows) == 1
    incident = rows[0]
    assert incident["service"] == "orders"
    assert incident["cause_class"] == "error_burst"
    assert incident["runbook_id"] == "clear_fault"
    assert incident["diagnosis_mode"] == "heuristic"
    assert incident["confidence"] == pytest.approx(1.0)
    assert incident["verified_at"] is not None
    assert incident["detected_at"] is not None

    events = await event_rows(db, incident["id"])
    assert [(e["from_state"], e["to_state"]) for e in events] == HAPPY_PATH

    proposal = await scalar(db, "SELECT row_to_json(p) FROM proposals p WHERE incident_id = :id", id=incident["id"])
    proposal = json.loads(proposal) if isinstance(proposal, str) else proposal
    assert proposal["decision"] == "approve"
    assert proposal["decided_by"] == "safety"
    assert proposal["blast_radius"] == pytest.approx(2 / 6)
    assert "api-gateway" in proposal["impacted"]

    executions = await scalar(db, "SELECT COUNT(*) FROM executions WHERE incident_id = :id", id=incident["id"])
    assert executions == 1
    status = await scalar(db, "SELECT status FROM executions WHERE incident_id = :id", id=incident["id"])
    assert status == "verified"

    await wait_for(lambda: _has_postmortem(swarm, incident["id"]), timeout=20)
    assert swarm.memory.count() == 1
    stats = await scalar(
        db, "SELECT successes FROM runbook_stats WHERE runbook_id = 'clear_fault' AND service = 'orders'"
    )
    assert stats == 1

    await wait_for(lambda: _non_empty(closed), timeout=10)
    assert closed[0].outcome.value == "resolved"
    assert all(v >= 0 for v in closed[0].durations_sec.values())
    assert set(closed[0].durations_sec) >= {"detected", "triaged", "diagnosing", "proposed", "remediating", "verifying"}


async def _has_postmortem(swarm: Swarm, incident_id: UUID) -> bool:
    return (swarm.settings.postmortem_dir / f"{incident_id}.md").exists()


async def _non_empty(items: list[Any]) -> bool:
    return bool(items)


async def test_duplicate_delivery_opens_one_incident(swarm: Swarm, db: Db, control: Bus) -> None:
    await swarm.start_orchestrator()
    anomaly = make_anomaly("orders")
    for _ in range(3):
        await control.publish(Subjects.anomaly("orders"), anomaly)
    await wait_for(lambda: _state_is(db, "diagnosing"), timeout=20)
    await control.js.publish(Subjects.anomaly("orders"), anomaly.model_dump_json().encode())
    await wait_for(lambda: _state_is(db, "diagnosing"), timeout=5)
    assert len(await incident_rows(db)) == 1
    claimed = await scalar(
        db,
        "SELECT COUNT(*) FROM processed_messages WHERE msg_id = :id AND agent = 'orchestrator'",
        id=anomaly.msg_id,
    )
    assert claimed == 1
    anomalies = await scalar(db, "SELECT COUNT(*) FROM anomalies")
    assert anomalies == 1


@pytest.mark.usefixtures("target_mocks")
@pytest.mark.parametrize(("human", "expected_outcome"), [(Decision.approve, "resolved"), (Decision.deny, "escalated")])
async def test_needs_human_waits_then_decides(
    swarm: Swarm, db: Db, control: Bus, human: Decision, expected_outcome: str
) -> None:
    await swarm.start_all(diagnosis=_low_confidence)
    await control.publish(Subjects.anomaly("inventory"), make_anomaly("inventory"))

    await wait_for(lambda: _needs_human(db), timeout=30)
    incident = (await incident_rows(db))[0]
    assert incident["state"] == "proposed"
    assert incident["needs_human"] is True
    remaining = (incident["deadline_at"] - datetime.now(tz=UTC)).total_seconds()
    assert 540 < remaining <= 600
    reason = await scalar(db, "SELECT reason FROM proposals WHERE incident_id = :id", id=incident["id"])
    assert "0.85" in reason or "confidence" in reason.lower()
    radius = await scalar(db, "SELECT blast_radius FROM proposals WHERE incident_id = :id", id=incident["id"])
    assert radius == pytest.approx(0.5)

    await control.publish(
        Subjects.INCIDENT_DECISION,
        SafetyDecision(
            source_agent="argusctl",
            incident_id=incident["id"],
            decision=human,
            reason="operator decision",
            blast_radius=radius,
            impacted=[],
            decided_by="human:test",
        ),
    )
    await wait_for(lambda: _state_is(db, "closed", outcome=expected_outcome), timeout=45)
    decided_by = await scalar(db, "SELECT decided_by FROM proposals WHERE incident_id = :id", id=incident["id"])
    assert decided_by == "human:test"
    events = await event_rows(db, incident["id"])
    assert ("proposed", "proposed") in [(e["from_state"], e["to_state"]) for e in events]


async def _needs_human(db: Db) -> bool:
    rows = await incident_rows(db)
    return bool(rows) and rows[0]["state"] == "proposed" and rows[0]["needs_human"] is True


async def test_orchestrator_restart_recovers_timeouts(swarm: Swarm, db: Db, control: Bus) -> None:
    await swarm.start_orchestrator()
    await control.publish(Subjects.anomaly("payments"), make_anomaly("payments"))
    await wait_for(lambda: _state_is(db, "diagnosing"), timeout=20)
    incident = (await incident_rows(db))[0]
    deadline = incident["deadline_at"]
    assert 20 <= (deadline - datetime.now(tz=UTC)).total_seconds() <= 30

    await swarm.stop_orchestrator()
    async with db.transaction() as conn:
        await conn.execute(
            text("UPDATE incidents SET deadline_at = :past WHERE id = :id"),
            {"past": datetime.now(tz=UTC) - timedelta(seconds=5), "id": incident["id"]},
        )
    assert (await incident_rows(db))[0]["state"] == "diagnosing"

    await swarm.start_orchestrator()
    await wait_for(lambda: _state_is(db, "closed", outcome="escalated"), timeout=15)
    events = await event_rows(db, incident["id"])
    last = events[-1]
    assert (last["from_state"], last["to_state"]) == ("diagnosing", "closed")
    payload = last["payload"] if isinstance(last["payload"], dict) else json.loads(last["payload"])
    assert payload["reason"] == "timeout"
    assert payload["state"] == "diagnosing"


async def test_correlation_joins_dependency_anomaly(swarm: Swarm, db: Db, control: Bus) -> None:
    await swarm.start_orchestrator()
    first = make_anomaly("orders")
    await control.publish(Subjects.anomaly("orders"), first)
    await wait_for(lambda: _state_is(db, "diagnosing"), timeout=20)
    incident_a = (await incident_rows(db))[0]

    second = make_anomaly("inventory", signal=first.signal, at=first.first_breach_at + timedelta(seconds=5))
    await control.publish(Subjects.anomaly("inventory"), second)
    await wait_for(lambda: _anomaly_attached(db, second.msg_id, incident_a["id"]), timeout=20)
    assert len(await incident_rows(db)) == 1

    async with db.transaction() as conn:
        await conn.execute(
            text("UPDATE incidents SET state = 'closed', outcome = 'escalated', closed_at = :at WHERE id = :id"),
            {"at": datetime.now(tz=UTC) - timedelta(minutes=2), "id": incident_a["id"]},
        )
    third = make_anomaly("payments", at=datetime.now(tz=UTC))
    await control.publish(Subjects.anomaly("payments"), third)
    await wait_for(lambda: _count_incidents(db, 2), timeout=20)
    rows = await incident_rows(db)
    assert rows[1]["service"] == "payments"
    assert rows[1]["state"] == State.diagnosing.value
    attached = await scalar(db, "SELECT incident_id FROM anomalies WHERE id = :id", id=third.msg_id)
    assert attached == rows[1]["id"]


async def _anomaly_attached(db: Db, anomaly_id: UUID, incident_id: UUID) -> bool:
    attached = await scalar(db, "SELECT incident_id FROM anomalies WHERE id = :id", id=anomaly_id)
    return attached == incident_id


async def _count_incidents(db: Db, count: int) -> bool:
    return len(await incident_rows(db)) == count
