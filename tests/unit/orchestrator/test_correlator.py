from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from hypothesis import given
from hypothesis import settings as hsettings
from hypothesis import strategies as st

from argus.orchestrator.correlator import CorrelationContext, correlate, neighbours_of, severity_for
from argus.shared.models import Anomaly, IncidentRecord, Severity, Signal, State

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


def anomaly(service="orders", signal=Signal.error_rate, value=0.1, baseline=0.01, first=T0):
    return Anomaly(
        source_agent="observer",
        service=service,
        signal=signal,
        value=value,
        baseline=baseline,
        zscore=4.0,
        first_breach_at=first,
        detected_at=first + timedelta(seconds=5),
    )


def incident(service, opened_at, state=State.diagnosing, closed_at=None):
    return IncidentRecord(
        id=uuid4(),
        service=service,
        root_service=service,
        state=state,
        severity=None,
        outcome=None,
        opened_at=opened_at,
        updated_at=opened_at,
        closed_at=closed_at,
        deadline_at=None,
        cause_class=None,
        runbook_id=None,
        confidence=None,
        needs_human=False,
        fast_path=False,
        diagnosis_mode=None,
    )


def test_attach_to_open_incident_on_same_service():
    open_here = incident("orders", T0 - timedelta(minutes=2))
    decision = correlate(anomaly(), CorrelationContext(open_for_service=open_here), T0, window_sec=30)
    assert decision.kind == "attach"
    assert decision.incident_id == open_here.id


def test_attach_to_neighbour_within_window():
    neighbour = incident("inventory", T0 - timedelta(seconds=20))
    decision = correlate(anomaly(), CorrelationContext(open_neighbours=[neighbour]), T0, window_sec=30)
    assert decision.kind == "attach"
    assert decision.incident_id == neighbour.id


def test_neighbour_outside_window_opens_new():
    neighbour = incident("inventory", T0 - timedelta(seconds=45))
    decision = correlate(anomaly(), CorrelationContext(open_neighbours=[neighbour]), T0, window_sec=30)
    assert decision.kind == "open"


def test_recently_closed_is_ignored():
    closed = incident("orders", T0 - timedelta(minutes=1), state=State.closed, closed_at=T0 - timedelta(seconds=4))
    decision = correlate(anomaly(), CorrelationContext(recently_closed=closed), T0, window_sec=30)
    assert decision.kind == "ignore"


def test_closed_long_ago_opens_new():
    closed = incident("orders", T0 - timedelta(minutes=1), state=State.closed, closed_at=T0 - timedelta(seconds=15))
    decision = correlate(anomaly(), CorrelationContext(recently_closed=closed), T0, window_sec=30)
    assert decision.kind == "open"


def test_open_on_service_beats_neighbour():
    here = incident("orders", T0)
    neighbour = incident("inventory", T0)
    ctx = CorrelationContext(open_for_service=here, open_neighbours=[neighbour])
    assert correlate(anomaly(), ctx, T0, window_sec=30).incident_id == here.id


def test_neighbours_are_direct_callers_and_dependencies_only(topology):
    assert neighbours_of(topology, "orders") == {"api-gateway", "inventory", "payments"}
    assert neighbours_of(topology, "api-gateway") == {"orders"}
    assert neighbours_of(topology, "inventory") == {"orders"}


@pytest.mark.parametrize(
    ("service", "signal", "value", "baseline", "expected"),
    [
        ("api-gateway", Signal.error_rate, 0.25, 0.0, Severity.sev1),
        ("orders", Signal.health, 1.0, 0.0, Severity.sev1),
        ("orders", Signal.container_down, 1.0, 0.0, Severity.sev1),
        ("orders", Signal.error_rate, 0.25, 0.0, Severity.sev2),
        ("api-gateway", Signal.error_rate, 0.10, 0.0, Severity.sev2),
        ("orders", Signal.latency_p95, 0.9, 0.2, Severity.sev2),
        ("orders", Signal.latency_p95, 0.5, 0.2, Severity.sev3),
        ("orders", Signal.cpu_rate, 0.95, 0.1, Severity.sev3),
        ("orders", Signal.rss, 1e9, 1e8, Severity.sev3),
    ],
)
def test_severity_rules(topology, service, signal, value, baseline, expected):
    assert severity_for(anomaly(service, signal, value, baseline), topology) is expected


@given(st.integers(min_value=-120, max_value=120), st.integers(min_value=0, max_value=60))
@hsettings(max_examples=100)
def test_correlation_is_deterministic_and_window_bounded(offset, window):
    neighbour = incident("inventory", T0 + timedelta(seconds=offset))
    ctx = CorrelationContext(open_neighbours=[neighbour])
    first = correlate(anomaly(), ctx, T0, window_sec=window)
    second = correlate(anomaly(), ctx, T0, window_sec=window)
    assert first == second
    assert (first.kind == "attach") == (abs(offset) <= window)
