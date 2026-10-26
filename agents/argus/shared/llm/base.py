from typing import Any, Protocol


class LLMError(Exception):
    pass


class LLM(Protocol):
    @property
    def name(self) -> str: ...

    async def complete_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_output_tokens: int = 1024,
        timeout: float = 20.0,
    ) -> dict[str, Any]: ...
