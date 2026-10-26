from collections.abc import Callable
from dataclasses import dataclass

from argus.diagnoser.evidence import AnomalySummary, Evidence
from argus.shared.models import CauseClass, Hypothesis, Signal

RUNBOOK_FOR: dict[CauseClass, str] = {
    CauseClass.container_kill: "restart_container",
    CauseClass.cpu_spike: "clear_fault",
    CauseClass.memory_leak: "clear_fault",
    CauseClass.error_burst: "clear_fault",
    CauseClass.latency_injection: "reset_proxy",
    CauseClass.dependency_outage: "reset_proxy",
    CauseClass.none: "scale_noop",
}

CPU_CORES_THRESHOLD = 0.8
RSS_RISE_RATIO = 1.10
SYMPTOM_SIGNALS = {Signal.synthetic, Signal.error_rate, Signal.latency_p95, Signal.log_errors}


@dataclass(frozen=True)
class Match:
    cause_class: CauseClass
    cause_service: str
    explained: tuple[str, ...]
    strength: int
    rationale: str


Matcher = Callable[[Evidence], Match | None]


def _keys(anomalies: list[AnomalySummary]) -> set[str]:
    return {a.signal_key for a in anomalies}


def _dependency_keys(keys: set[str], signal: Signal) -> list[str]:
    prefix = f"{signal}:"
    return sorted(k for k in keys if k.startswith(prefix))


def _dependency_name(key: str) -> str:
    return key.split(":", 1)[1]


def _explained(keys: set[str], wanted: set[str]) -> tuple[str, ...]:
    return tuple(sorted(keys & wanted))


def _rss_rising(evidence: Evidence) -> bool:
    for a in evidence.anomalies:
        if a.signal == Signal.rss and a.monotonic:
            return True
    series = evidence.series("rss")
    if series is None or series.first is None or series.last is None or series.first <= 0:
        return False
    return series.last >= series.first * RSS_RISE_RATIO


def _latency_rising(evidence: Evidence, keys: set[str]) -> bool:
    if Signal.latency_p95 in keys:
        return True
    series = evidence.series("latency_p95")
    if series is None or series.first is None or series.last is None or series.first <= 0:
        return False
    return series.last >= series.first * 2


def _cpu_high(evidence: Evidence, keys: set[str]) -> bool:
    for a in evidence.anomalies:
        if a.signal == Signal.cpu_rate and a.value > CPU_CORES_THRESHOLD:
            return True
    series = evidence.series("cpu_rate")
    return Signal.cpu_rate in keys and series is not None and (series.peak or 0.0) > CPU_CORES_THRESHOLD


def _dependency_unhealthy(evidence: Evidence) -> list[str]:
    return sorted(d for d in evidence.dependencies if d in evidence.health and not evidence.health[d].healthy)


def match_container_kill(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    health = evidence.health_of(evidence.service)
    exited = health.container_state in {"exited", "dead", "missing", "created"} or Signal.container_down in keys
    failing = not health.healthy or Signal.health in keys
    if not (failing and exited):
        return None
    wanted = {str(Signal.health), str(Signal.container_down), *(str(s) for s in SYMPTOM_SIGNALS)}
    wanted |= {k for k in keys if k.startswith("dependency_")}
    return Match(
        CauseClass.container_kill,
        evidence.service,
        _explained(keys, wanted),
        strength=6,
        rationale=f"{evidence.service} fails its health probe and its container is {health.container_state}",
    )


def match_memory_leak(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    if not _rss_rising(evidence):
        return None
    wanted = {str(Signal.rss), str(Signal.latency_p95), str(Signal.cpu_rate), str(Signal.synthetic)}
    return Match(
        CauseClass.memory_leak,
        evidence.service,
        _explained(keys, wanted),
        strength=5,
        rationale=f"resident memory of {evidence.service} rises monotonically across the window",
    )


def match_cpu_spike(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    if not (_cpu_high(evidence, keys) and _latency_rising(evidence, keys)):
        return None
    wanted = {str(Signal.cpu_rate), str(Signal.latency_p95), str(Signal.synthetic)}
    return Match(
        CauseClass.cpu_spike,
        evidence.service,
        _explained(keys, wanted),
        strength=5,
        rationale=f"{evidence.service} burns more than {CPU_CORES_THRESHOLD} cores while latency rises",
    )


def match_error_burst(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    if Signal.error_rate not in keys:
        return None
    if _dependency_keys(keys, Signal.dependency_errors) or _dependency_keys(keys, Signal.dependency_latency):
        return None
    if _dependency_unhealthy(evidence):
        return None
    wanted = {str(Signal.error_rate), str(Signal.log_errors), str(Signal.synthetic)}
    return Match(
        CauseClass.error_burst,
        evidence.service,
        _explained(keys, wanted),
        strength=4,
        rationale=f"{evidence.service} returns 5xx with no dependency anomaly",
    )


def match_latency_injection(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    slow = _dependency_keys(keys, Signal.dependency_latency)
    if not slow or not _latency_rising(evidence, keys):
        return None
    failing = set(_dependency_unhealthy(evidence))
    errors = {_dependency_name(k) for k in _dependency_keys(keys, Signal.dependency_errors)}
    candidates = [k for k in slow if _dependency_name(k) not in failing and _dependency_name(k) not in errors]
    if not candidates:
        return None
    wanted = {str(Signal.latency_p95), str(Signal.synthetic), *candidates}
    dependency = _dependency_name(candidates[0])
    return Match(
        CauseClass.latency_injection,
        evidence.service,
        _explained(keys, wanted),
        strength=5,
        rationale=f"calls from {evidence.service} to {dependency} are slow while {dependency} itself is healthy",
    )


def match_dependency_outage(evidence: Evidence) -> Match | None:
    keys = _keys(evidence.anomalies)
    errors = _dependency_keys(keys, Signal.dependency_errors)
    failing = _dependency_unhealthy(evidence)
    if not errors and not failing:
        return None
    dependency = _dependency_name(errors[0]) if errors else failing[0]
    wanted = {
        str(Signal.error_rate),
        str(Signal.log_errors),
        str(Signal.synthetic),
        str(Signal.latency_p95),
        *errors,
        *_dependency_keys(keys, Signal.dependency_latency),
    }
    return Match(
        CauseClass.dependency_outage,
        evidence.service,
        _explained(keys, wanted),
        strength=5,
        rationale=f"calls from {evidence.service} to {dependency} time out or fail",
    )


RULES: tuple[Matcher, ...] = (
    match_container_kill,
    match_dependency_outage,
    match_latency_injection,
    match_memory_leak,
    match_cpu_spike,
    match_error_burst,
)


def _to_hypothesis(match: Match, role: str, evidence: Evidence) -> Hypothesis:
    first_ts = evidence.first_anomaly_ts.get(match.cause_service)
    return Hypothesis(
        role=role if role in ("primary", "advocate", "devil") else "primary",
        cause_class=match.cause_class,
        cause_service=match.cause_service,
        explained_signals=list(match.explained),
        first_cause_ts=first_ts,
        runbook_id=RUNBOOK_FOR[match.cause_class],
        rationale=match.rationale,
    )


def _ranked_matches(evidence: Evidence) -> list[Match]:
    found = [m for m in (rule(evidence) for rule in RULES) if m is not None]
    found.sort(key=lambda m: (len(m.explained), m.strength), reverse=True)
    return found


def _dependency_with_anomalies(evidence: Evidence) -> str | None:
    for dep in evidence.dependencies:
        if evidence.anomalies_of(dep) or not evidence.health_of(dep).healthy:
            return dep
    return None


class HeuristicDiagnoser:
    @property
    def name(self) -> str:
        return "heuristic"

    def primary(self, evidence: Evidence) -> Hypothesis:
        matches = _ranked_matches(evidence)
        if matches:
            return _to_hypothesis(matches[0], "primary", evidence)
        return Hypothesis(
            role="primary",
            cause_class=CauseClass.none,
            cause_service=evidence.service,
            explained_signals=[],
            runbook_id=RUNBOOK_FOR[CauseClass.none],
            rationale="no rule explains the observed signals",
        )

    def advocate(self, evidence: Evidence, primary: Hypothesis | None = None) -> Hypothesis:
        first = primary or self.primary(evidence)
        for match in _ranked_matches(evidence):
            if match.cause_class != first.cause_class or match.cause_service != first.cause_service:
                return _to_hypothesis(match, "advocate", evidence)
        dependency = _dependency_with_anomalies(evidence) or (
            evidence.dependencies[0] if evidence.dependencies else None
        )
        if dependency is not None:
            keys = _keys(evidence.anomalies)
            return Hypothesis(
                role="advocate",
                cause_class=CauseClass.dependency_outage,
                cause_service=dependency,
                explained_signals=sorted(k for k in keys if k.endswith(f":{dependency}")),
                first_cause_ts=evidence.first_anomaly_ts.get(dependency),
                runbook_id=RUNBOOK_FOR[CauseClass.dependency_outage],
                rationale=f"the symptoms on {evidence.service} could originate in {dependency}",
            )
        alternative = CauseClass.error_burst if first.cause_class != CauseClass.error_burst else CauseClass.cpu_spike
        return Hypothesis(
            role="advocate",
            cause_class=alternative,
            cause_service=evidence.service,
            explained_signals=[],
            runbook_id=RUNBOOK_FOR[alternative],
            rationale="an alternative in-process fault on the same service",
        )

    def devil(self, evidence: Evidence) -> Hypothesis:
        dependency = _dependency_with_anomalies(evidence)
        if dependency is not None:
            dep_keys = _keys(evidence.anomalies_of(dependency))
            cause = CauseClass.dependency_outage
            own_keys = _keys(evidence.anomalies)
            explained = sorted(k for k in own_keys if k.endswith(f":{dependency}"))
            detail = ", ".join(sorted(dep_keys)) or "unhealthy"
            return Hypothesis(
                role="devil",
                cause_class=cause,
                cause_service=dependency,
                explained_signals=explained,
                first_cause_ts=evidence.first_anomaly_ts.get(dependency),
                runbook_id=RUNBOOK_FOR[cause],
                rationale=f"{evidence.service} only shows downstream symptoms of {dependency} ({detail})",
            )
        return Hypothesis(
            role="devil",
            cause_class=CauseClass.none,
            cause_service=evidence.service,
            explained_signals=[],
            first_cause_ts=evidence.first_anomaly_ts.get(evidence.service),
            runbook_id=RUNBOOK_FOR[CauseClass.none],
            rationale="the anomaly is noise within normal variance; no action is warranted",
        )

    def hypotheses(self, evidence: Evidence) -> list[Hypothesis]:
        primary = self.primary(evidence)
        return [primary, self.advocate(evidence, primary), self.devil(evidence)]
