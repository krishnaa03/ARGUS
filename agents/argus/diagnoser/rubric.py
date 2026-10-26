from dataclasses import dataclass

from argus.diagnoser.evidence import Evidence
from argus.shared.models import CauseClass, Hypothesis, HypothesisScore
from argus.shared.topology import Topology

COVERAGE_POINTS = 40.0
TEMPORAL_POINTS = 30.0
GRAPH_POINTS = 30.0
SIBLING_POINTS = 15.0
AGREEMENT_BONUS = 0.10
FALSE_POSITIVE_THRESHOLD = 70.0


def evidence_coverage(hypothesis: Hypothesis, evidence: Evidence) -> float:
    observed = set(evidence.observed_signals)
    if not observed:
        return 0.0
    explained = {s for s in hypothesis.explained_signals if s in observed}
    return COVERAGE_POINTS * len(explained) / len(observed)


def temporal_order(hypothesis: Hypothesis, evidence: Evidence) -> float:
    cause_ts = evidence.first_anomaly_ts.get(hypothesis.cause_service)
    if cause_ts is None:
        return 0.0
    affected = [ts for name, ts in evidence.first_anomaly_ts.items() if name != hypothesis.cause_service]
    return TEMPORAL_POINTS if all(cause_ts <= ts for ts in affected) else 0.0


def graph_plausibility(hypothesis: Hypothesis, evidence: Evidence, topology: Topology) -> float:
    cause = hypothesis.cause_service
    if cause == evidence.service or cause in topology.dependencies_of(evidence.service):
        return GRAPH_POINTS
    if cause in topology.siblings_of(evidence.service):
        return SIBLING_POINTS
    return 0.0


def score(hypothesis: Hypothesis, evidence: Evidence, topology: Topology) -> HypothesisScore:
    return HypothesisScore(
        evidence_coverage=evidence_coverage(hypothesis, evidence),
        temporal_order=temporal_order(hypothesis, evidence),
        graph_plausibility=graph_plausibility(hypothesis, evidence, topology),
    )


@dataclass(frozen=True)
class Verdict:
    winner: int
    confidence: float
    false_positive: bool


def verdict(hypotheses: list[Hypothesis], scores: list[HypothesisScore], evidence: Evidence) -> Verdict:
    if not hypotheses or len(hypotheses) != len(scores):
        msg = "hypotheses and scores must be non-empty and aligned"
        raise ValueError(msg)
    winner = 0
    for index, item in enumerate(scores):
        if item.total > scores[winner].total:
            winner = index
    chosen = hypotheses[winner]
    primary = hypotheses[0]
    confidence = scores[winner].total / 100.0
    agrees = chosen.cause_class == primary.cause_class and chosen.cause_service == primary.cause_service
    if agrees:
        confidence += AGREEMENT_BONUS
    confidence = min(1.0, round(confidence, 4))
    is_none = chosen.cause_class is CauseClass.none
    false_positive = is_none and (scores[winner].total >= FALSE_POSITIVE_THRESHOLD or not evidence.observed_signals)
    return Verdict(winner=winner, confidence=confidence, false_positive=false_positive)
