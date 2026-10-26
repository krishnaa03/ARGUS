import asyncio
import json
from typing import Any

from openai import AsyncOpenAI

from argus.shared.llm.base import LLMError


class OpenAILLM:
    def __init__(self, api_key: str, model: str) -> None:
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = model

    @property
    def name(self) -> str:
        return f"openai:{self._model}"

    async def complete_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_output_tokens: int = 1024,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        try:
            response = await asyncio.wait_for(
                self._client.chat.completions.create(
                    model=self._model,
                    temperature=temperature,
                    max_tokens=max_output_tokens,
                    response_format={"type": "json_object"},
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                ),
                timeout=timeout,
            )
        except TimeoutError as exc:
            raise LLMError(f"openai timeout after {timeout}s") from exc
        except Exception as exc:
            raise LLMError(f"openai request failed: {exc}") from exc
        text = response.choices[0].message.content or ""
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"openai returned non-JSON: {text[:200]}") from exc
        if not isinstance(parsed, dict):
            raise LLMError("openai returned a non-object JSON value")
        return parsed
