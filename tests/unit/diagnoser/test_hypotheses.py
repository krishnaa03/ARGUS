import pytest

from argus.diagnoser.heuristic import HeuristicDiagnoser
from argus.diagnoser.hypotheses import PROMPTS, HypothesisGenerator
from argus.shared.llm import FakeLLM, LLMError
from argus.shared.models import CauseClass


def make(settings, topology, llm):
    return HypothesisGenerator(settings, topology, llm, HeuristicDiagnoser())


def test_prompts_loaded():
    assert set(PROMPTS) == {"system", "primary", "advocate", "devil"}


async def test_heuristic_mode_without_llm(settings, topology, load_evidence):
    gen = make(settings, topology, None)
    assert gen.mode == "heuristic"
    hs = await gen.generate(load_evidence("cpu_spike"))
    assert hs[0].cause_class is CauseClass.cpu_spike


async def test_llm_happy_path_and_runbook_override(settings, topology, load_evidence, load_llm_json):
    llm = FakeLLM()
    llm.queue(load_llm_json("primary_ok"), load_llm_json("advocate_ok"), load_llm_json("devil_ok"))
    gen = make(settings, topology, llm)
    assert gen.mode == "llm"
    hs = await gen.generate(load_evidence("dependency_outage"))
    assert [h.role for h in hs] == ["primary", "advocate", "devil"]
    assert hs[0].cause_class is CauseClass.dependency_outage
    assert hs[1].cause_class is CauseClass.error_burst
    assert hs[1].runbook_id == "clear_fault"
    assert "made_up_signal" not in hs[1].explained_signals
    assert hs[2].cause_class is CauseClass.none
    assert [c.temperature for c in llm.calls] == [0.2, 0.9, 0.9]
    assert "dependency_outage" in llm.calls[1].user
    assert "orders" in llm.calls[0].system
    assert gen.llm_calls == [("primary", "ok"), ("advocate", "ok"), ("devil", "ok")]


async def test_llm_bad_json_then_retry_success(settings, topology, load_evidence, load_llm_json):
    llm = FakeLLM()
    llm.queue("{not json", load_llm_json("primary_ok"), load_llm_json("advocate_ok"), load_llm_json("devil_ok"))
    gen = make(settings, topology, llm)
    hs = await gen.generate(load_evidence("dependency_outage"))
    assert hs[0].cause_class is CauseClass.dependency_outage
    assert len(llm.calls) == 4
    assert gen.llm_calls[0] == ("primary", "error")


async def test_two_failures_fall_back_to_heuristic_for_that_role_only(settings, topology, load_evidence, load_llm_json):
    llm = FakeLLM()
    llm.queue(load_llm_json("invalid"), LLMError("boom"), load_llm_json("advocate_ok"), load_llm_json("devil_ok"))
    gen = make(settings, topology, llm)
    ev = load_evidence("container_kill")
    hs = await gen.generate(ev)
    assert hs[0].cause_class is CauseClass.container_kill
    assert hs[0].role == "primary"
    assert hs[1].cause_class is CauseClass.error_burst
    assert hs[2].cause_class is CauseClass.none
    assert gen.llm_calls[:2] == [("primary", "invalid"), ("primary", "error")]


async def test_timeout_falls_back_without_retry(settings, topology, load_evidence):
    llm = FakeLLM(latency_sec=5.0)
    gen = make(settings, topology, llm)
    hs = await gen.generate(load_evidence("memory_leak"))
    assert hs[0].cause_class is CauseClass.memory_leak
    assert len(llm.calls) == 3
    assert all(result == "error" for _, result in gen.llm_calls)


async def test_unknown_service_from_llm_is_clamped_to_incident_service(settings, topology, load_evidence):
    llm = FakeLLM()
    llm.queue(
        {
            "cause_class": "cpu_spike",
            "cause_service": "mainframe",
            "explained_signals": "cpu_rate",
            "first_cause_ts": "",
            "runbook_id": "x",
            "rationale": "r",
        },
        {
            "cause_class": "none",
            "cause_service": "orders",
            "explained_signals": None,
            "first_cause_ts": None,
            "runbook_id": "scale_noop",
            "rationale": "",
        },
        {
            "cause_class": "none",
            "cause_service": "orders",
            "explained_signals": [],
            "first_cause_ts": "null",
            "runbook_id": "scale_noop",
            "rationale": "",
        },
    )
    gen = make(settings, topology, llm)
    hs = await gen.generate(load_evidence("cpu_spike"))
    assert hs[0].cause_service == "orders"
    assert hs[0].explained_signals == ["cpu_rate"]
    assert hs[0].runbook_id == "clear_fault"
    assert hs[0].first_cause_ts is not None


@pytest.mark.parametrize("role", ["primary", "advocate", "devil"])
def test_user_prompt_contains_evidence(settings, topology, load_evidence, role):
    gen = make(settings, topology, None)
    ev = load_evidence("latency_injection")
    prior = HeuristicDiagnoser().primary(ev)
    text = gen.user_prompt(role, ev, prior)
    assert '"observed_signals"' in text
    assert "orders" in text
