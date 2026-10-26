import pytest

from argus.diagnoser import rubric
from argus.diagnoser.heuristic import RUNBOOK_FOR, HeuristicDiagnoser
from argus.shared.models import CauseClass

CLASSES = ["container_kill", "memory_leak", "cpu_spike", "error_burst", "latency_injection", "dependency_outage"]


@pytest.mark.parametrize("name", CLASSES)
def test_heuristic_resolves_every_injectable_class(load_evidence, topology, name):
    ev = load_evidence(name)
    hs = HeuristicDiagnoser().hypotheses(ev)
    assert [h.role for h in hs] == ["primary", "advocate", "devil"]
    assert hs[0].cause_class == CauseClass(name)
    assert hs[0].cause_service == "orders"
    assert hs[0].runbook_id == RUNBOOK_FOR[CauseClass(name)]
    assert set(hs[0].explained_signals) <= set(ev.observed_signals)
    assert hs[0].explained_signals
    scores = [rubric.score(h, ev, topology) for h in hs]
    verdict = rubric.verdict(hs, scores, ev)
    assert verdict.winner == 0
    assert verdict.confidence >= 0.6
    assert not verdict.false_positive


def test_advocate_differs_from_primary(load_evidence):
    for name in CLASSES:
        ev = load_evidence(name)
        hs = HeuristicDiagnoser().hypotheses(ev)
        assert (hs[1].cause_class, hs[1].cause_service) != (hs[0].cause_class, hs[0].cause_service)


def test_devil_argues_false_positive_without_dependency_anomalies(load_evidence):
    ev = load_evidence("memory_leak")
    devil = HeuristicDiagnoser().devil(ev)
    assert devil.cause_class is CauseClass.none
    assert devil.explained_signals == []
    assert devil.runbook_id == "scale_noop"


def test_devil_blames_dependency_when_it_has_anomalies(load_evidence):
    ev = load_evidence("downstream_symptom")
    devil = HeuristicDiagnoser().devil(ev)
    assert devil.cause_service == "orders"
    assert devil.cause_class is CauseClass.dependency_outage


def test_quiet_evidence_yields_none_primary(load_evidence):
    ev = load_evidence("quiet")
    hs = HeuristicDiagnoser().hypotheses(ev)
    assert hs[0].cause_class is CauseClass.none
    assert hs[2].cause_class is CauseClass.none


def test_error_burst_not_chosen_when_dependency_is_failing(load_evidence):
    ev = load_evidence("dependency_outage")
    primary = HeuristicDiagnoser().primary(ev)
    assert primary.cause_class is CauseClass.dependency_outage


def test_latency_injection_requires_healthy_dependency(load_evidence):
    ev = load_evidence("latency_injection")
    ev.health["inventory"].healthy = False
    primary = HeuristicDiagnoser().primary(ev)
    assert primary.cause_class is CauseClass.dependency_outage
