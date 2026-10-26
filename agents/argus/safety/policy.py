from dataclasses import dataclass

from argus.shared.models import Decision
from argus.shared.topology import Topology

LOW_BAND_MAX = 0.34
MID_BAND_MAX = 0.67
LOW_BAND_MIN_CONFIDENCE = 0.6
MID_BAND_MIN_CONFIDENCE = 0.85
NOOP_RUNBOOK = "scale_noop"
KNOWN_RUNBOOKS: frozenset[str] = frozenset({"restart_container", "clear_fault", "reset_proxy", NOOP_RUNBOOK})


@dataclass(frozen=True)
class Verdict:
    decision: Decision
    code: str
    reason: str

    @property
    def text(self) -> str:
        return f"{self.code}: {self.reason}"


def _band(radius: float) -> tuple[str, float | None]:
    if radius <= LOW_BAND_MAX:
        return "low", LOW_BAND_MIN_CONFIDENCE
    if radius <= MID_BAND_MAX:
        return "mid", MID_BAND_MIN_CONFIDENCE
    return "high", None


def _hard_rules(topology: Topology, target: str, runbook_id: str, known_runbooks: frozenset[str]) -> Verdict | None:
    if target not in topology.services and target not in topology.infrastructure:
        return Verdict(Decision.deny, "unknown_target", f"{target} is not in the topology")
    if runbook_id not in known_runbooks:
        return Verdict(Decision.deny, "unknown_runbook", f"runbook {runbook_id} is not known")
    if topology.is_banned(target):
        return Verdict(Decision.needs_human, "banned_target", f"{target} is infrastructure and always needs a human")
    if runbook_id == NOOP_RUNBOOK:
        return Verdict(Decision.approve, "noop", "no-op runbook is always safe")
    return None


def _band_rule(radius: float, confidence: float) -> Verdict:
    band, threshold = _band(radius)
    if threshold is None:
        return Verdict(Decision.needs_human, "high_blast_radius", f"blast radius {radius:.2f} exceeds {MID_BAND_MAX}")
    if confidence >= threshold:
        return Verdict(
            Decision.approve,
            f"auto_{band}",
            f"blast radius {radius:.2f} in {band} band and confidence {confidence:.2f} >= {threshold}",
        )
    return Verdict(
        Decision.needs_human,
        "low_confidence",
        f"confidence {confidence:.2f} below {threshold} required for blast radius {radius:.2f}",
    )


def evaluate(
    topology: Topology,
    *,
    target: str,
    runbook_id: str,
    confidence: float,
    radius: float,
    known_runbooks: frozenset[str] = KNOWN_RUNBOOKS,
) -> Verdict:
    hard = _hard_rules(topology, target, runbook_id, known_runbooks)
    if hard is not None:
        return hard
    return _band_rule(radius, confidence)
