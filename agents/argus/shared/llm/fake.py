import asyncio
import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from argus.shared.llm.base import LLMError

Responder = Callable[[str, str, float], dict[str, Any] | Exception | str]


@dataclass
class FakeCall:
    system: str
    user: str
    temperature: float
    max_output_tokens: int


@dataclass
class FakeLLM:
    responses: deque[dict[str, Any] | Exception | str] = field(default_factory=deque)
    responder: Responder | None = None
    latency_sec: float = 0.0
    calls: list[FakeCall] = field(default_factory=list)

    @property
    def name(self) -> str:
        return "fake"

    def queue(self, *items: dict[str, Any] | Exception | str) -> None:
        self.responses.extend(items)

    async def complete_json(
        self,
        *,
        system: str,
        user: str,
        temperature: float,
        max_output_tokens: int = 1024,
        timeout: float = 20.0,
    ) -> dict[str, Any]:
        self.calls.append(FakeCall(system, user, temperature, max_output_tokens))
        if self.latency_sec:
            if self.latency_sec > timeout:
                raise LLMError("fake timeout")
            await asyncio.sleep(self.latency_sec)
        if self.responder is not None:
            item = self.responder(system, user, temperature)
        elif self.responses:
            item = self.responses.popleft()
        else:
            raise LLMError("fake llm has no scripted response")
        if isinstance(item, Exception):
            raise item
        if isinstance(item, str):
            try:
                parsed = json.loads(item)
            except json.JSONDecodeError as exc:
                raise LLMError(f"unparseable response: {exc}") from exc
            if not isinstance(parsed, dict):
                raise LLMError("response is not a JSON object")
            return parsed
        return item
