import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from argus.diagnoser import rubric
from argus.diagnoser.evidence import Evidence
from argus.diagnoser.hypotheses import HypothesisGenerator
from argus.shared.logging import get_logger
from argus.shared.models import Diagnosis, Hypothesis, HypothesisScore, MemoryHit, Outcome
from argus.shared.settings import Settings
from argus.shared.topology import Topology

log = get_logger(__name__)

FAST_PATH_CONFIDENCE = 0.85
StatsLookup = Callable[[str, str], Awaitable[tuple[int, int]]]


class DebateEngine:
    def __init__(
        self,
        settings: Settings,
        topology: Topology,
        generator: HypothesisGenerator,
        *,
        stats: StatsLookup,
        agent: str = "diagnoser",
    ) -> None:
        self.settings = settings
        self.topology = topology
        self.generator = generator
        self.stats = stats
        self.agent = agent

    async def fast_path_hit(self, evidence: Evidence) -> MemoryHit | None:
        if not self.settings.argus_memory_enabled or not evidence.memory_hits:
            return None
        top = max(evidence.memory_hits, key=lambda h: h.similarity)
        if top.similarity < self.settings.memory_fast_path_similarity:
            return None
        if top.service != evidence.service or top.outcome is not Outcome.resolved:
            return None
        successes, failures = await self.stats(top.runbook_id, top.service)
        if successes <= failures:
            return None
        return top

    async def run(self, evidence: Evidence, *, incident_id: UUID, started: float | None = None) -> Diagnosis:
        t0 = started if started is not None else time.monotonic()
        hit = await self.fast_path_hit(evidence)
        if hit is not None:
            return self._fast_path(evidence, hit, incident_id, t0)
        hypotheses = await self.generator.generate(evidence)
        scores = [rubric.score(h, evidence, self.topology) for h in hypotheses]
        verdict = rubric.verdict(hypotheses, scores, evidence)
        chosen = hypotheses[verdict.winner]
        log.info(
            "debate_verdict",
            mode=self.generator.mode,
            winner=verdict.winner,
            totals=[s.total for s in scores],
            cause_class=chosen.cause_class,
            cause_service=chosen.cause_service,
            confidence=verdict.confidence,
            false_positive=verdict.false_positive,
        )
        return Diagnosis(
            source_agent=self.agent,
            incident_id=incident_id,
            service=evidence.service,
            hypotheses=hypotheses,
            scores=scores,
            winner=verdict.winner,
            confidence=verdict.confidence,
            mode=self.generator.mode,
            false_positive=verdict.false_positive,
            cause_class=chosen.cause_class,
            cause_service=chosen.cause_service,
            runbook_id=chosen.runbook_id,
            duration_ms=int((time.monotonic() - t0) * 1000),
            memory_hits=evidence.memory_hits,
        )

    def _fast_path(self, evidence: Evidence, hit: MemoryHit, incident_id: UUID, t0: float) -> Diagnosis:
        hypothesis = Hypothesis(
            role="primary",
            cause_class=hit.cause_class,
            cause_service=hit.service,
            explained_signals=list(evidence.observed_signals),
            first_cause_ts=evidence.first_anomaly_ts.get(hit.service),
            runbook_id=hit.runbook_id,
            rationale=f"matches resolved incident {hit.incident_id} with similarity {hit.similarity:.2f}",
        )
        score = HypothesisScore(
            evidence_coverage=rubric.evidence_coverage(hypothesis, evidence),
            temporal_order=rubric.temporal_order(hypothesis, evidence),
            graph_plausibility=rubric.graph_plausibility(hypothesis, evidence, self.topology),
        )
        log.info("fast_path_taken", matched=str(hit.incident_id), similarity=hit.similarity)
        return Diagnosis(
            source_agent=self.agent,
            incident_id=incident_id,
            service=evidence.service,
            hypotheses=[hypothesis],
            scores=[score],
            winner=0,
            confidence=FAST_PATH_CONFIDENCE,
            mode="fast_path",
            false_positive=False,
            cause_class=hit.cause_class,
            cause_service=hit.service,
            runbook_id=hit.runbook_id,
            duration_ms=int((time.monotonic() - t0) * 1000),
            memory_hits=evidence.memory_hits,
        )
