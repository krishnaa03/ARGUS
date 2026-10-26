from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID

from argus.shared.models import Anomaly, IncidentRecord, Severity, Signal
from argus.shared.topology import Topology

CorrelationKind = Literal["attach", "ignore", "open"]
CLOSED_GRACE_SEC = 10.0
GATEWAY_SEV1_ERROR_RATE = 0.20
SEV2_ERROR_RATE = 0.05
SEV2_LATENCY_MULTIPLIER = 3.0


@dataclass(frozen=True)
class CorrelationContext:
    open_for_service: IncidentRecord | None = None
    open_neighbours: list[IncidentRecord] = field(default_factory=list)
    recently_closed: IncidentRecord | None = None


@dataclass(frozen=True)
class CorrelationDecision:
    kind: CorrelationKind
    incident_id: UUID | None = None
    reason: str = ""


def neighbours_of(topology: Topology, service: str) -> set[str]:
    return {
        name
        for name in topology.direct_dependencies_of(service) | topology.direct_callers_of(service)
        if name in topology.services
    }


def correlate(
    anomaly: Anomaly,
    context: CorrelationContext,
    now: datetime,
    *,
    window_sec: float,
    closed_grace_sec: float = CLOSED_GRACE_SEC,
) -> CorrelationDecision:
    if context.open_for_service is not None:
        return CorrelationDecision("attach", context.open_for_service.id, "open incident on service")
    window = timedelta(seconds=window_sec)
    for incident in sorted(context.open_neighbours, key=lambda i: i.opened_at):
        if abs(incident.opened_at - anomaly.first_breach_at) <= window:
            return CorrelationDecision("attach", incident.id, f"open incident on neighbour {incident.service}")
    closed = context.recently_closed
    if (
        closed is not None
        and closed.closed_at is not None
        and now - closed.closed_at <= timedelta(seconds=closed_grace_sec)
    ):
        return CorrelationDecision("ignore", closed.id, "incident closed moments ago")
    return CorrelationDecision("open", None, "no correlated incident")


def severity_for(anomaly: Anomaly, topology: Topology) -> Severity:
    on_gateway = anomaly.service == topology.gateway
    if anomaly.signal in {Signal.health, Signal.container_down}:
        return Severity.sev1
    if on_gateway and anomaly.signal is Signal.error_rate and anomaly.value > GATEWAY_SEV1_ERROR_RATE:
        return Severity.sev1
    if anomaly.signal is Signal.error_rate and anomaly.value > SEV2_ERROR_RATE:
        return Severity.sev2
    if (
        anomaly.signal is Signal.latency_p95
        and anomaly.baseline > 0
        and anomaly.value > SEV2_LATENCY_MULTIPLIER * anomaly.baseline
    ):
        return Severity.sev2
    return Severity.sev3
