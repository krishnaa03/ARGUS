from datetime import UTC, datetime
from uuid import uuid4

import pytest

from argus.diagnoser.debate import FAST_PATH_CONFIDENCE, DebateEngine
from argus.diagnoser.heuristic import HeuristicDiagnoser
from argus.diagnoser.hypotheses import HypothesisGenerator
from argus.shared.llm import FakeLLM
from argus.shared.models import CauseClass, MemoryHit, Outcome, Severity


def hit(**overrides) -> MemoryHit:
    base = {
        "incident_id": uuid4(),
        "similarity": 0.95,
        "service": "orders",
        "cause_class": CauseClass.memory_leak,
        "runbook_id": "clear_fault",
        "outcome": Outcome.resolved,
        "severity": Severity.sev2,
        "opened_at": datetime(2026, 10, 26, tzinfo=UTC),
        "postmortem_path": "docs/postmortems/x.md",
    }
    base.update(overrides)
    return MemoryHit(**base)


def engine(settings, topology, llm=None, stats=(3, 0)):
    calls = []

    async def lookup(runbook_id: str, service: str) -> tuple[int, int]:
        calls.append((runbook_id, service))
        return stats

    gen = HypothesisGenerator(settings, topology, llm, HeuristicDiagnoser())
    eng = DebateEngine(settings, topology, gen, stats=lookup)
    return eng, calls


async def test_fast_path_taken_when_all_conditions_hold(settings, topology, load_evidence):
    llm = FakeLLM()
    eng, calls = engine(settings, topology, llm)
    ev = load_evidence("memory_leak")
    ev.memory_hits = [hit(similarity=0.91), hit(similarity=0.5, cause_class=CauseClass.cpu_spike)]
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.mode == "fast_path"
    assert d.confidence == FAST_PATH_CONFIDENCE
    assert d.cause_class is CauseClass.memory_leak
    assert d.runbook_id == "clear_fault"
    assert len(d.hypotheses) == 1
    assert d.winner == 0
    assert llm.calls == []
    assert calls == [("clear_fault", "orders")]
    assert d.memory_hits == ev.memory_hits


@pytest.mark.parametrize(
    "update",
    [
        {"similarity": 0.89},
        {"service": "payments"},
        {"outcome": Outcome.rolled_back},
    ],
)
async def test_fast_path_skipped_when_hit_does_not_qualify(settings, topology, load_evidence, update):
    eng, _calls = engine(settings, topology)
    ev = load_evidence("memory_leak")
    ev.memory_hits = [hit(**update)]
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.mode == "heuristic"
    assert len(d.hypotheses) == 3


async def test_fast_path_skipped_when_runbook_stats_are_poor(settings, topology, load_evidence):
    eng, calls = engine(settings, topology, stats=(1, 1))
    ev = load_evidence("memory_leak")
    ev.memory_hits = [hit()]
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.mode == "heuristic"
    assert calls == [("clear_fault", "orders")]


async def test_fast_path_skipped_when_memory_disabled(settings, topology, load_evidence):
    settings = settings.model_copy(update={"argus_memory_enabled": False})
    eng, calls = engine(settings, topology)
    ev = load_evidence("memory_leak")
    ev.memory_hits = [hit()]
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.mode == "heuristic"
    assert calls == []


async def test_full_debate_produces_transcript(settings, topology, load_evidence):
    eng, _ = engine(settings, topology)
    ev = load_evidence("container_kill")
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.mode == "heuristic"
    assert len(d.hypotheses) == len(d.scores) == 3
    assert d.cause_class is CauseClass.container_kill
    assert d.runbook_id == "restart_container"
    assert d.false_positive is False
    assert d.duration_ms >= 0
    assert d.source_agent == "diagnoser"


async def test_quiet_window_can_close_as_false_positive(settings, topology, load_evidence):
    eng, _ = engine(settings, topology)
    ev = load_evidence("quiet")
    d = await eng.run(ev, incident_id=ev.incident_id)
    assert d.cause_class is CauseClass.none
    assert d.false_positive is True
    assert d.runbook_id == "scale_noop"
