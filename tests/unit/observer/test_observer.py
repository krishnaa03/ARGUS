from datetime import UTC, datetime, timedelta

from argus.observer.detector import Detector, Sample
from argus.observer.main import Observer
from argus.shared.models import Signal

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


class Recorder:
    def __init__(self):
        self.published = []

    async def publish(self, subject, message):
        self.published.append((subject, message))


async def test_tick_runs_all_probes_and_publishes_after_two_breaches():
    async def failing(now):
        raise RuntimeError("prometheus down")

    async def health(now):
        return [Sample("orders", Signal.health, 1.0, now)]

    recorder = Recorder()
    observer = Observer({"metrics": failing, "health": health}, Detector(), recorder.publish)
    assert await observer.tick(T0) == []
    anomalies = await observer.tick(T0 + timedelta(seconds=5))
    assert len(anomalies) == 1
    assert recorder.published[0][0] == "argus.anomaly.orders"
    assert recorder.published[0][1].signal is Signal.health
    assert recorder.published[0][1].source_agent == "observer"


async def test_probe_timeout_does_not_block_others():
    import asyncio

    async def slow(now):
        await asyncio.sleep(5)
        return []

    async def quick(now):
        return [Sample("orders", Signal.error_rate, 0.5, now)]

    recorder = Recorder()
    observer = Observer({"slow": slow, "quick": quick}, Detector(), recorder.publish, probe_timeout_sec=0.05)
    await observer.tick(T0)
    anomalies = await observer.tick(T0 + timedelta(seconds=5))
    assert [a.signal for a in anomalies] == [Signal.error_rate]


async def test_loop_stops_on_event_and_survives_tick_errors():
    import asyncio

    calls = 0

    async def probe(now):
        nonlocal calls
        calls += 1
        return []

    class BrokenDetector:
        def observe(self, sample):
            raise RuntimeError("boom")

    recorder = Recorder()
    observer = Observer({"p": probe}, BrokenDetector(), recorder.publish)
    stop = asyncio.Event()

    async def stopper():
        await asyncio.sleep(0.07)
        stop.set()

    await asyncio.gather(observer.loop(0.02, stop), stopper())
    assert calls >= 2
