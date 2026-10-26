import asyncio
import json
from typing import Any

from google import genai
from google.genai import types

from argus.shared.llm.base import LLMError


class GeminiLLM:
    def __init__(self, api_key: str, model: str) -> None:
        self._client = genai.Client(api_key=api_key)
        self._model = model

    @property
    def name(self) -> str:
        return f"gemini:{self._model}"

    async def complete_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_output_tokens: int = 1024,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            max_output_tokens=max_output_tokens,
            response_mime_type="application/json",
        )
        try:
            response = await asyncio.wait_for(
                self._client.aio.models.generate_content(model=self._model, contents=user, config=config),
                timeout=timeout,
            )
        except TimeoutError as exc:
            raise LLMError(f"gemini timeout after {timeout}s") from exc
        except Exception as exc:
            raise LLMError(f"gemini request failed: {exc}") from exc
        text = response.text or ""
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"gemini returned non-JSON: {text[:200]}") from exc
        if not isinstance(parsed, dict):
            raise LLMError("gemini returned a non-object JSON value")
        return parsed
