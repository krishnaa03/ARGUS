from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import settings as hsettings
from hypothesis import strategies as st

from argus.diagnoser import rubric
from argus.diagnoser.evidence import Evidence
from argus.shared.models import CauseClass, Hypothesis, HypothesisScore


def hyp(cause_class: CauseClass, service: str, explained: list[str], role: str = "primary") -> Hypothesis:
    return Hypothesis(
        role=role, cause_class=cause_class, cause_service=service, explained_signals=explained, runbook_id="clear_fault"
    )


def test_evidence_coverage_counts_only_observed_signals(load_evidence):
    ev = load_evidence("dependency_outage")
    h = hyp(CauseClass.dependency_outage, "orders", ["error_rate", "log_errors", "not_a_signal"])
    assert rubric.evidence_coverage(h, ev) == pytest.approx(40 * 2 / 4)


def test_evidence_coverage_full_and_empty(load_evidence):
    ev = load_evidence("error_burst")
    assert rubric.evidence_coverage(hyp(CauseClass.error_burst, "orders", ev.observed_signals), ev) == 40
    assert rubric.evidence_coverage(hyp(CauseClass.error_burst, "orders", []), ev) == 0
    quiet = load_evidence("quiet")
    assert rubric.evidence_coverage(hyp(CauseClass.error_burst, "payments", ["error_rate"]), quiet) == 0


def test_temporal_order_requires_cause_first(load_evidence):
    ev = load_evidence("container_kill")
    assert rubric.temporal_order(hyp(CauseClass.container_kill, "orders", []), ev) == 30
    assert rubric.temporal_order(hyp(CauseClass.container_kill, "api-gateway", []), ev) == 0
    assert rubric.temporal_order(hyp(CauseClass.container_kill, "inventory", []), ev) == 0


def test_graph_plausibility_levels(load_evidence, topology):
    ev = load_evidence("error_burst")
    assert rubric.graph_plausibility(hyp(CauseClass.error_burst, "orders", []), ev, topology) == 30
    assert rubric.graph_plausibility(hyp(CauseClass.error_burst, "inventory", []), ev, topology) == 30
    assert rubric.graph_plausibility(hyp(CauseClass.error_burst, "api-gateway", []), ev, topology) == 0
    gateway_ev = load_evidence("downstream_symptom")
    assert rubric.graph_plausibility(hyp(CauseClass.error_burst, "orders", []), gateway_ev, topology) == 30
    inventory_ev = ev.model_copy(update={"service": "inventory"})
    assert rubric.graph_plausibility(hyp(CauseClass.error_burst, "payments", []), inventory_ev, topology) == 15


def test_verdict_picks_highest_total_and_adds_agreement_bonus(load_evidence):
    ev = load_evidence("error_burst")
    hs = [
        hyp(CauseClass.error_burst, "orders", ev.observed_signals),
        hyp(CauseClass.cpu_spike, "orders", [], "advocate"),
        hyp(CauseClass.none, "orders", [], "devil"),
    ]
    scores = [
        HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=30),
        HypothesisScore(evidence_coverage=0, temporal_order=30, graph_plausibility=30),
        HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=30),
    ]
    v = rubric.verdict(hs, scores, ev)
    assert v.winner == 0
    assert v.confidence == 1.0
    assert v.false_positive is False


def test_verdict_bonus_when_winner_agrees_with_primary(load_evidence):
    ev = load_evidence("error_burst")
    hs = [
        hyp(CauseClass.error_burst, "orders", []),
        hyp(CauseClass.error_burst, "orders", ev.observed_signals, "advocate"),
        hyp(CauseClass.none, "orders", [], "devil"),
    ]
    scores = [
        HypothesisScore(evidence_coverage=0, temporal_order=30, graph_plausibility=30),
        HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=30),
        HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=0),
    ]
    v = rubric.verdict(hs, scores, ev)
    assert v.winner == 1
    assert v.confidence == 1.0
    hs[1] = hyp(CauseClass.cpu_spike, "orders", ev.observed_signals, "advocate")
    assert rubric.verdict(hs, scores, ev).confidence == pytest.approx(1.0)
    scores[1] = HypothesisScore(evidence_coverage=20, temporal_order=30, graph_plausibility=30)
    assert rubric.verdict(hs, scores, ev).confidence == pytest.approx(0.8)


def test_verdict_tie_prefers_lower_index(load_evidence):
    ev = load_evidence("error_burst")
    hs = [
        hyp(CauseClass.error_burst, "orders", []),
        hyp(CauseClass.cpu_spike, "orders", [], "advocate"),
        hyp(CauseClass.none, "orders", [], "devil"),
    ]
    same = HypothesisScore(evidence_coverage=10, temporal_order=30, graph_plausibility=30)
    assert rubric.verdict(hs, [same, same, same], ev).winner == 0


def test_false_positive_requires_none_class_and_threshold(load_evidence):
    ev = load_evidence("error_burst")
    hs = [
        hyp(CauseClass.error_burst, "orders", []),
        hyp(CauseClass.cpu_spike, "orders", [], "advocate"),
        hyp(CauseClass.none, "orders", [], "devil"),
    ]
    low = [HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=0)] * 2 + [
        HypothesisScore(evidence_coverage=0, temporal_order=30, graph_plausibility=30)
    ]
    assert rubric.verdict(hs, low, ev).false_positive is False
    high = [*low[:2], HypothesisScore(evidence_coverage=40, temporal_order=30, graph_plausibility=30)]
    assert rubric.verdict(hs, high, ev).false_positive is True
    quiet = load_evidence("quiet")
    none_wins = [HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=0)] * 2 + [
        HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=30)
    ]
    assert rubric.verdict(hs, none_wins, quiet).false_positive is True


def test_verdict_rejects_misaligned_inputs(load_evidence):
    ev = load_evidence("quiet")
    with pytest.raises(ValueError):
        rubric.verdict([], [], ev)
    with pytest.raises(ValueError):
        rubric.verdict([hyp(CauseClass.none, "orders", [])], [], ev)


def test_rubric_closes_false_positive_via_devil_in_quiet_window(load_evidence, topology):
    ev = load_evidence("quiet")
    devil = hyp(CauseClass.none, "payments", [], "devil")
    s = rubric.score(devil, ev, topology)
    assert s.total == 30
    v = rubric.verdict(
        [hyp(CauseClass.error_burst, "payments", []), devil, devil],
        [HypothesisScore(evidence_coverage=0, temporal_order=0, graph_plausibility=30), s, s],
        ev,
    )
    assert v.winner == 0 or v.false_positive


SIGNALS = [
    "health",
    "error_rate",
    "latency_p95",
    "cpu_rate",
    "rss",
    "synthetic",
    "dependency_errors:postgres",
    "dependency_latency:inventory",
]
SERVICES = ["api-gateway", "orders", "inventory", "payments", "postgres", "redis", "ghost"]
BASE = datetime(2026, 10, 27, 10, 0, tzinfo=UTC)


@st.composite
def evidence_and_hypothesis(draw):
    service = draw(st.sampled_from(SERVICES[:4]))
    observed = draw(st.lists(st.sampled_from(SIGNALS), unique=True, max_size=len(SIGNALS)))
    first_ts = draw(
        st.dictionaries(
            st.sampled_from(SERVICES[:4]),
            st.integers(min_value=0, max_value=100).map(lambda s: BASE + timedelta(seconds=s)),
            max_size=4,
        )
    )
    ev = Evidence(
        incident_id="12345678-1234-5678-1234-567812345678",
        service=service,
        window_start=BASE,
        window_end=BASE,
        observed_signals=sorted(observed),
        first_anomaly_ts=first_ts,
    )
    h = Hypothesis(
        role=draw(st.sampled_from(["primary", "advocate", "devil"])),
        cause_class=draw(st.sampled_from(list(CauseClass))),
        cause_service=draw(st.sampled_from(SERVICES)),
        explained_signals=draw(st.lists(st.sampled_from([*SIGNALS, "bogus"]), max_size=10)),
        runbook_id="clear_fault",
    )
    return ev, h


@hsettings(max_examples=200, deadline=None)
@given(evidence_and_hypothesis())
def test_rubric_components_stay_within_bounds_and_are_deterministic(topology, pair):
    ev, h = pair
    a = rubric.score(h, ev, topology)
    b = rubric.score(h, ev, topology)
    assert a == b
    assert 0 <= a.evidence_coverage <= 40
    assert a.temporal_order in (0, 30)
    assert a.graph_plausibility in (0, 15, 30)
    assert 0 <= a.total <= 100


@hsettings(max_examples=100, deadline=None)
@given(st.lists(evidence_and_hypothesis(), min_size=1, max_size=3))
def test_verdict_confidence_bounded(topology, pairs):
    ev = pairs[0][0]
    hs = [h for _, h in pairs]
    scores = [rubric.score(h, ev, topology) for h in hs]
    v = rubric.verdict(hs, scores, ev)
    assert 0 <= v.winner < len(hs)
    assert 0.0 <= v.confidence <= 1.0
    assert all(scores[v.winner].total >= s.total for s in scores)
