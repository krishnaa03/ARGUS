import json
from datetime import datetime
from importlib import resources
from string import Template
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator

from argus.diagnoser.evidence import RUNBOOK_IDS, Evidence
from argus.diagnoser.heuristic import RUNBOOK_FOR, HeuristicDiagnoser
from argus.shared.llm import LLM, LLMError
from argus.shared.logging import get_logger
from argus.shared.models import CauseClass, Hypothesis, HypothesisRole
from argus.shared.settings import Settings
from argus.shared.topology import Topology

log = get_logger(__name__)

TEMPERATURES: dict[HypothesisRole, float] = {"primary": 0.2, "advocate": 0.9, "devil": 0.9}
MAX_OUTPUT_TOKENS = 600
MAX_ATTEMPTS = 2
PROMPT_FILES: dict[str, str] = {
    "system": "system.txt",
    "primary": "primary.txt",
    "advocate": "advocate.txt",
    "devil": "devil.txt",
}


def _load_prompt(name: str) -> Template:
    text = (resources.files("argus.diagnoser") / "prompts" / PROMPT_FILES[name]).read_text(encoding="utf-8")
    return Template(text)


PROMPTS: dict[str, Template] = {name: _load_prompt(name) for name in PROMPT_FILES}


class LLMHypothesisOutput(BaseModel):
    model_config = ConfigDict(extra="ignore")

    cause_class: CauseClass
    cause_service: str
    explained_signals: list[str] = []
    first_cause_ts: datetime | None = None
    runbook_id: str
    rationale: str = ""

    @field_validator("explained_signals", mode="before")
    @classmethod
    def _coerce_signals(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(v) for v in value]
        return [str(value)]

    @field_validator("first_cause_ts", mode="before")
    @classmethod
    def _coerce_ts(cls, value: Any) -> Any:
        if value in ("", "null", None):
            return None
        return value


GenerationMode = Literal["llm", "heuristic"]


class HypothesisGenerator:
    def __init__(self, settings: Settings, topology: Topology, llm: LLM | None, heuristic: HeuristicDiagnoser) -> None:
        self.settings = settings
        self.topology = topology
        self.llm = llm
        self.heuristic = heuristic
        self.llm_calls: list[tuple[str, str]] = []

    @property
    def mode(self) -> GenerationMode:
        return "llm" if self.llm is not None else "heuristic"

    async def generate(self, evidence: Evidence) -> list[Hypothesis]:
        if self.llm is None:
            return self.heuristic.hypotheses(evidence)
        primary = await self._llm_role("primary", evidence, None)
        if primary is None:
            primary = self.heuristic.primary(evidence)
        advocate = await self._llm_role("advocate", evidence, primary)
        if advocate is None:
            advocate = self.heuristic.advocate(evidence, primary)
        devil = await self._llm_role("devil", evidence, primary)
        if devil is None:
            devil = self.heuristic.devil(evidence)
        return [primary, advocate, devil]

    def system_prompt(self) -> str:
        return PROMPTS["system"].substitute(
            cause_classes=", ".join(c.value for c in CauseClass),
            services=", ".join(self.topology.service_names),
            runbooks=", ".join(RUNBOOK_IDS),
        )

    def user_prompt(self, role: HypothesisRole, evidence: Evidence, prior: Hypothesis | None) -> str:
        evidence_json = json.dumps(evidence.compact(), separators=(",", ":"), default=str)
        return PROMPTS[role].substitute(
            service=evidence.service,
            evidence_json=evidence_json,
            prior_class=prior.cause_class.value if prior else "",
            prior_service=prior.cause_service if prior else "",
            dependencies=", ".join(evidence.dependencies) or "none",
        )

    async def _llm_role(self, role: HypothesisRole, evidence: Evidence, prior: Hypothesis | None) -> Hypothesis | None:
        if self.llm is None:
            return None
        system = self.system_prompt()
        user = self.user_prompt(role, evidence, prior)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                raw = await self.llm.complete_json(
                    system=system,
                    user=user,
                    temperature=TEMPERATURES[role],
                    max_output_tokens=MAX_OUTPUT_TOKENS,
                    timeout=self.settings.llm_timeout_sec,
                )
                parsed = LLMHypothesisOutput.model_validate(raw)
            except LLMError as exc:
                self.llm_calls.append((role, "error"))
                log.warning("llm_call_failed", role=role, attempt=attempt, error=str(exc))
                if "timeout" in str(exc).lower():
                    break
                continue
            except ValidationError as exc:
                self.llm_calls.append((role, "invalid"))
                log.warning("llm_output_invalid", role=role, attempt=attempt, error=str(exc))
                continue
            self.llm_calls.append((role, "ok"))
            return self._to_hypothesis(role, parsed, evidence)
        log.warning("llm_role_fallback", role=role)
        return None

    def _to_hypothesis(self, role: HypothesisRole, parsed: LLMHypothesisOutput, evidence: Evidence) -> Hypothesis:
        cause_service = parsed.cause_service if parsed.cause_service in self.topology.services else evidence.service
        observed = set(evidence.observed_signals)
        explained = sorted({s for s in parsed.explained_signals if s in observed})
        first_ts = parsed.first_cause_ts or evidence.first_anomaly_ts.get(cause_service)
        expected = RUNBOOK_FOR[parsed.cause_class]
        if parsed.runbook_id != expected:
            log.info("runbook_overridden", role=role, given=parsed.runbook_id, expected=expected)
        return Hypothesis(
            role=role,
            cause_class=parsed.cause_class,
            cause_service=cause_service,
            explained_signals=explained,
            first_cause_ts=first_ts,
            runbook_id=expected,
            rationale=parsed.rationale[:500],
        )
