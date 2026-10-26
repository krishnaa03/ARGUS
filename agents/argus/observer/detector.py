from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from itertools import pairwise
from typing import Literal

from argus.observer.windows import RollingWindow
from argus.shared.models import Anomaly, Signal

BreachKind = Literal["absolute", "zscore", "monotonic"]

ABSOLUTE_THRESHOLDS: dict[Signal, float] = {
    Signal.error_rate: 0.05,
    Signal.latency_p95: 1.0,
    Signal.cpu_rate: 0.8,
    Signal.log_errors: 20.0,
    Signal.dependency_errors: 0.5,
    Signal.dependency_latency: 0.8,
}
BINARY_SIGNALS: frozenset[Signal] = frozenset({Signal.health, Signal.container_down})
MONOTONIC_RUN = 6
MONOTONIC_RISE_FRACTION = 0.10


@dataclass(frozen=True)
class Sample:
    service: str
    signal: Signal
    value: float
    at: datetime
    dependency: str | None = None
    failed: bool = False

    @property
    def key(self) -> tuple[str, Signal, str | None]:
        return (self.service, self.signal, self.dependency)


@dataclass(frozen=True)
class Breach:
    kind: BreachKind
    baseline: float
    zscore: float


@dataclass
class KeyState:
    window: RollingWindow
    recent: deque[float] = field(default_factory=lambda: deque(maxlen=MONOTONIC_RUN))
    streak: int = 0
    first_breach_at: datetime | None = None
    last_emitted_at: datetime | None = None


def absolute_breach(sample: Sample) -> bool:
    if sample.signal is Signal.synthetic:
        return sample.failed
    if sample.signal in BINARY_SIGNALS:
        return sample.value >= 1.0
    threshold = ABSOLUTE_THRESHOLDS.get(sample.signal)
    return threshold is not None and sample.value > threshold


def monotonic_rise(values: deque[float]) -> bool:
    if len(values) < MONOTONIC_RUN:
        return False
    items = list(values)
    if any(b <= a for a, b in pairwise(items)):
        return False
    first = items[0]
    return first > 0 and (items[-1] - first) > MONOTONIC_RISE_FRACTION * first


class Detector:
    def __init__(
        self,
        *,
        window_sec: float = 300.0,
        min_samples: int = 24,
        zscore_threshold: float = 3.0,
        consecutive: int = 2,
        renotify_sec: float = 30.0,
        source_agent: str = "observer",
    ) -> None:
        self._window_sec = window_sec
        self._min_samples = min_samples
        self._zscore_threshold = zscore_threshold
        self._consecutive = consecutive
        self._renotify = timedelta(seconds=renotify_sec)
        self._source = source_agent
        self._states: dict[tuple[str, Signal, str | None], KeyState] = {}

    def state_for(self, sample: Sample) -> KeyState:
        state = self._states.get(sample.key)
        if state is None:
            state = KeyState(window=RollingWindow(self._window_sec))
            self._states[sample.key] = state
        return state

    def evaluate(self, state: KeyState, sample: Sample) -> Breach | None:
        baseline = state.window.mean()
        z = state.window.zscore(sample.value) if len(state.window) >= self._min_samples else None
        if absolute_breach(sample):
            return Breach("absolute", baseline, z or 0.0)
        if z is not None and z > self._zscore_threshold:
            return Breach("zscore", baseline, z)
        if sample.signal is Signal.rss and monotonic_rise(state.recent):
            return Breach("monotonic", baseline, z or 0.0)
        return None

    def observe(self, sample: Sample) -> Anomaly | None:
        state = self.state_for(sample)
        state.window.prune(sample.at)
        state.recent.append(sample.value)
        breach = self.evaluate(state, sample)
        if breach is None:
            state.streak = 0
            state.first_breach_at = None
            state.last_emitted_at = None
            state.window.add(sample.at, sample.value)
            return None
        state.streak += 1
        if state.first_breach_at is None:
            state.first_breach_at = sample.at
        if state.streak < self._consecutive:
            return None
        if state.last_emitted_at is not None and sample.at - state.last_emitted_at < self._renotify:
            return None
        state.last_emitted_at = sample.at
        return self._anomaly(sample, breach, state.first_breach_at)

    def _anomaly(self, sample: Sample, breach: Breach, first_breach_at: datetime) -> Anomaly:
        return Anomaly(
            source_agent=self._source,
            at=sample.at,
            service=sample.service,
            signal=sample.signal,
            value=sample.value,
            baseline=breach.baseline,
            zscore=breach.zscore,
            first_breach_at=first_breach_at,
            detected_at=sample.at,
            dependency=sample.dependency,
            monotonic=breach.kind == "monotonic",
            detail={
                "signal": str(sample.signal),
                "threshold_kind": breach.kind,
                "raw_value": sample.value,
                "failed": sample.failed,
                "dependency": sample.dependency,
            },
        )
