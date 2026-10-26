import pytest
from hypothesis import given
from hypothesis import strategies as st

from argus.shared.embeddings import DIMENSION, FakeEmbedder, build_embedder, cosine
from argus.shared.llm import FakeLLM, LLMError, build_llm
from argus.shared.settings import Settings


async def test_fake_llm_scripted_and_recorded() -> None:
    llm = FakeLLM()
    llm.queue({"a": 1}, '{"b": 2}', LLMError("boom"), "not json")
    assert await llm.complete_json(system="s", user="u", temperature=0.2) == {"a": 1}
    assert await llm.complete_json(system="s", user="u", temperature=0.9) == {"b": 2}
    with pytest.raises(LLMError):
        await llm.complete_json(system="s", user="u", temperature=0.9)
    with pytest.raises(LLMError):
        await llm.complete_json(system="s", user="u", temperature=0.9)
    with pytest.raises(LLMError):
        await llm.complete_json(system="s", user="u", temperature=0.9)
    assert [c.temperature for c in llm.calls] == [0.2, 0.9, 0.9, 0.9, 0.9]


async def test_fake_llm_timeout() -> None:
    llm = FakeLLM(latency_sec=5)
    llm.queue({"x": 1})
    with pytest.raises(LLMError):
        await llm.complete_json(system="s", user="u", temperature=0, timeout=0.01)


def test_build_llm_resolution() -> None:
    assert build_llm(Settings(llm_provider="heuristic")) is None
    assert build_llm(Settings(llm_provider="auto", gemini_api_key=None, openai_api_key=None)) is None
    assert isinstance(build_llm(Settings(llm_provider="fake")), FakeLLM)
    with pytest.raises(LLMError):
        build_llm(Settings(llm_provider="gemini", gemini_api_key=None))
    assert Settings(llm_provider="auto", gemini_api_key="k").resolved_llm_provider == "gemini"
    assert Settings(llm_provider="auto", openai_api_key="k").resolved_llm_provider == "openai"


def test_fake_embedder_is_deterministic_and_normalised() -> None:
    e = build_embedder(Settings(embeddings_provider="fake"))
    assert isinstance(e, FakeEmbedder)
    a, b = e.embed(["orders memory leak rss rising", "orders memory leak rss rising"])
    assert a == b
    assert len(a) == DIMENSION
    assert cosine(a, b) == pytest.approx(1.0)
    c = e.embed(["payments latency injection"])[0]
    assert cosine(a, c) < 0.5


@given(st.text(min_size=1, max_size=50))
def test_fake_embedding_never_nan(text: str) -> None:
    vec = FakeEmbedder().embed([text])[0]
    assert all(v == v for v in vec)
    assert len(vec) == DIMENSION


def test_settings_log_level_validation() -> None:
    assert Settings(log_level="INFO").log_level == "info"
    with pytest.raises(ValueError, match="LOG_LEVEL"):
        Settings(log_level="loud")
