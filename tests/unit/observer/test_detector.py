from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import settings as hsettings
from hypothesis import strategies as st

from argus.observer.detector import Detector, Sample, absolute_breach, monotonic_rise
from argus.shared.models import Signal

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


def at(i: int, step: float = 5.0) -> datetime:
    return T0 + timedelta(seconds=i * step)


def feed(detector: Detector, signal: Signal, values: list[float], service: str = "orders") -> list:
    out = []
    for i, v in enumerate(values):
        anomaly = detector.observe(Sample(service, signal, v, at(i)))
        if anomaly is not None:
            out.append((i, anomaly))
    return out


def test_zscore_needs_min_samples():
    det = Detector(min_samples=24)
    values = [0.1] * 20 + [0.9, 0.9]
    assert feed(det, Signal.latency_p95, values) == []


def test_zscore_fires_on_step_after_two_consecutive():
    det = Detector(min_samples=24)
    base = [0.10 + (i % 3) * 0.01 for i in range(30)]
    values = [*base, 0.5, 0.5, 0.5]
    fired = feed(det, Signal.latency_p95, values)
    assert [i for i, _ in fired] == [31]
    anomaly = fired[0][1]
    assert anomaly.first_breach_at == at(30)
    assert anomaly.detected_at == at(31)
    assert anomaly.detail["threshold_kind"] == "zscore"
    assert anomaly.zscore > 3


def test_absolute_threshold_fires_without_warmup():
    det = Detector()
    fired = feed(det, Signal.error_rate, [0.0, 0.3, 0.3])
    assert [i for i, _ in fired] == [2]
    assert fired[0][1].detail["threshold_kind"] == "absolute"
    assert fired[0][1].first_breach_at == at(1)


def test_single_breach_does_not_fire():
    det = Detector()
    assert feed(det, Signal.error_rate, [0.0, 0.3, 0.0, 0.3, 0.0]) == []


def test_renotify_throttle_30s():
    det = Detector()
    values = [0.3] * 20
    fired = feed(det, Signal.error_rate, values)
    assert [i for i, _ in fired] == [1, 7, 13, 19]


def test_reset_after_recovery_requires_two_breaches_again():
    det = Detector()
    fired = feed(det, Signal.error_rate, [0.3, 0.3, 0.0, 0.3, 0.3])
    assert [i for i, _ in fired] == [1, 4]


def test_baseline_not_polluted_during_breach():
    det = Detector(min_samples=5)
    sample = Sample("orders", Signal.latency_p95, 0.1, at(0))
    feed(det, Signal.latency_p95, [0.1] * 10)
    state = det.state_for(sample)
    before = len(state.window)
    feed(det, Signal.latency_p95, [5.0] * 4)
    assert len(state.window) == before
    assert state.window.mean() == 0.1


def test_health_binary_signal():
    det = Detector()
    fired = feed(det, Signal.health, [0.0, 1.0, 1.0])
    assert [i for i, _ in fired] == [2]


def test_synthetic_failed_marker():
    det = Detector()
    out = []
    for i, failed in enumerate([False, True, True]):
        a = det.observe(Sample("api-gateway", Signal.synthetic, 1.0, at(i), failed=failed))
        if a is not None:
            out.append(i)
    assert out == [2]


def test_monotonic_rss_rule():
    det = Detector(min_samples=1000)
    rising = [100.0 + 3 * i for i in range(8)]
    fired = feed(det, Signal.rss, rising)
    assert fired
    assert fired[0][1].monotonic is True
    assert fired[0][1].detail["threshold_kind"] == "monotonic"


def test_monotonic_requires_ten_percent_rise():
    assert not monotonic_rise(__import__("collections").deque([100, 101, 102, 103, 104, 105]))
    assert monotonic_rise(__import__("collections").deque([100, 103, 106, 109, 112, 115]))
    assert not monotonic_rise(__import__("collections").deque([100, 103, 106, 106, 112, 115]))


def test_rss_has_no_absolute_threshold():
    assert not absolute_breach(Sample("orders", Signal.rss, 1e12, at(0)))


def test_dependency_keys_are_independent():
    det = Detector()
    a = det.observe(Sample("orders", Signal.dependency_errors, 1.0, at(0), dependency="inventory"))
    b = det.observe(Sample("orders", Signal.dependency_errors, 1.0, at(1), dependency="payments"))
    c = det.observe(Sample("orders", Signal.dependency_errors, 1.0, at(2), dependency="inventory"))
    assert a is None and b is None and c is not None
    assert c.dependency == "inventory"


@given(st.lists(st.floats(min_value=0.0, max_value=0.5), min_size=1, max_size=23))
@hsettings(max_examples=100)
def test_never_fires_below_min_samples_without_absolute_breach(values):
    det = Detector(min_samples=24)
    assert feed(det, Signal.latency_p95, values) == []


@given(st.floats(min_value=0.0, max_value=0.9), st.integers(min_value=30, max_value=80))
@hsettings(max_examples=50)
def test_constant_series_never_fires(value, n):
    det = Detector(min_samples=24)
    assert feed(det, Signal.latency_p95, [value] * n) == []
