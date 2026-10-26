from argus.shared.llm.base import LLM, LLMError
from argus.shared.llm.fake import FakeLLM
from argus.shared.settings import Settings


def build_llm(settings: Settings) -> LLM | None:
    provider = settings.resolved_llm_provider
    if provider == "heuristic":
        return None
    if provider == "fake":
        return FakeLLM()
    if provider == "gemini":
        from argus.shared.llm.gemini import GeminiLLM

        key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else ""
        if not key:
            msg = "LLM_PROVIDER=gemini requires GEMINI_API_KEY"
            raise LLMError(msg)
        return GeminiLLM(key, settings.gemini_model)
    from argus.shared.llm.openai import OpenAILLM

    key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else ""
    if not key:
        msg = "LLM_PROVIDER=openai requires OPENAI_API_KEY"
        raise LLMError(msg)
    return OpenAILLM(key, settings.openai_model)


__all__ = ["LLM", "FakeLLM", "LLMError", "build_llm"]
