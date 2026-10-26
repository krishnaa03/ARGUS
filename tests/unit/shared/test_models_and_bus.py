from datetime import UTC, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from argus.shared.bus import STREAMS, Subjects, stream_for
from argus.shared.models import (
    Anomaly,
    Decision,
    HypothesisScore,
    SafetyDecision,
    Signal,
    State,
    Transition,
)


def _anomaly(**kw: object) -> Anomaly:
    now = datetime.now(tz=UTC)
    base: dict[str, object] = {
        "source_agent": "observer",
        "service": "orders",
        "signal": Signal.error_rate,
        "value": 0.4,
        "baseline": 0.01,
        "zscore": 5.0,
        "first_breach_at": now,
        "detected_at": now,
    }
    base.update(kw)
    return Anomaly.model_validate(base)


def test_anomaly_signal_key_includes_dependency() -> None:
    assert _anomaly().signal_key == "error_rate"
    assert (
        _anomaly(signal=Signal.dependency_latency, dependency="inventory").signal_key == "dependency_latency:inventory"
    )


def test_messages_round_trip_json_with_msg_id() -> None:
    a = _anomaly()
    again = Anomaly.model_validate_json(a.model_dump_json())
    assert again.msg_id == a.msg_id
    assert again.schema_version == 1


def test_extra_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        _anomaly(unexpected=1)


def test_hypothesis_score_bounds() -> None:
    s = HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=30)
    assert s.total == 100
    with pytest.raises(ValidationError):
        HypothesisScore(evidence_coverage=41, temporal_order=0, graph_plausibility=0)


def test_argusctl_decision_shape_validates() -> None:
    payload = {
        "msg_id": str(uuid4()),
        "schema_version": 1,
        "at": "2026-10-27T10:00:00Z",
        "source_agent": "argusctl",
        "incident_id": str(uuid4()),
        "decision": "approve",
        "reason": "looks fine",
        "blast_radius": 0,
        "impacted": [],
        "decided_by": "human:krishna",
    }
    decision = SafetyDecision.model_validate(payload)
    assert decision.decision is Decision.approve


def test_transition_allows_null_from_state() -> None:
    t = Transition(
        source_agent="orchestrator",
        incident_id=uuid4(),
        service="orders",
        from_state=None,
        to_state=State.detected,
        by_agent="orchestrator",
    )
    assert t.from_state is None


def test_every_subject_maps_to_a_stream() -> None:
    for subject in (
        Subjects.anomaly("orders"),
        Subjects.INCIDENT_OPENED,
        Subjects.INCIDENT_TRANSITION,
        Subjects.INCIDENT_EVIDENCE,
        Subjects.INCIDENT_DIAGNOSIS,
        Subjects.INCIDENT_PROPOSAL,
        Subjects.INCIDENT_DECISION,
        Subjects.INCIDENT_EXECUTION,
        Subjects.INCIDENT_CLOSED,
        Subjects.AGENT_HEARTBEAT,
        Subjects.dlq("diagnoser"),
    ):
        assert stream_for(subject) in {s.name for s in STREAMS}


def test_memory_query_is_core_nats_not_jetstream() -> None:
    with pytest.raises(KeyError):
        stream_for(Subjects.MEMORY_QUERY)
