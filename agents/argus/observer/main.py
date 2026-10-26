import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from datetime import datetime

import httpx
from prometheus_client import Counter, Gauge, start_http_server

from argus.observer.detector import Detector, Sample
from argus.observer.probes.health import DockerContainerStates, HealthProbe
from argus.observer.probes.logs import LogsProbe
from argus.observer.probes.metrics import MetricsProbe
from argus.observer.probes.prometheus import PrometheusClient
from argus.observer.probes.synthetic import SyntheticProbe
from argus.shared.bus import Bus, Subjects, run_agent
from argus.shared.db import Db
from argus.shared.logging import configure_logging, get_logger
from argus.shared.models import Anomaly, utcnow
from argus.shared.settings import Settings, get_settings
from argus.shared.topology import Topology

log = get_logger(__name__)
AGENT = "observer"
PROBE_TIMEOUT_SEC = 8.0

SIGNAL_GAUGE = Gauge("argus_observer_signal", "Latest observed signal value", ["service", "signal", "dependency"])
ANOMALY_COUNTER = Counter("argus_observer_anomalies_total", "Anomalies published", ["service", "signal"])
PROBE_FAILURES = Counter("argus_observer_probe_failures_total", "Probe runs that failed", ["probe"])

Probe = Callable[[datetime], Awaitable[list[Sample]]]
Publisher = Callable[[str, Anomaly], Awaitable[None]]


class Observer:
    def __init__(
        self,
        probes: dict[str, Probe],
        detector: Detector,
        publish: Publisher,
        *,
        probe_timeout_sec: float = PROBE_TIMEOUT_SEC,
    ) -> None:
        self._probes = probes
        self._detector = detector
        self._publish = publish
        self._timeout = probe_timeout_sec

    async def tick(self, now: datetime | None = None) -> list[Anomaly]:
        now = now or utcnow()
        names = list(self._probes)
        results = await asyncio.gather(*(self._run_probe(name, now) for name in names), return_exceptions=True)
        anomalies: list[Anomaly] = []
        for name, result in zip(names, results, strict=True):
            if isinstance(result, BaseException):
                PROBE_FAILURES.labels(probe=name).inc()
                log.warning("probe_failed", probe=name, error=str(result))
                continue
            for sample in result:
                SIGNAL_GAUGE.labels(sample.service, str(sample.signal), sample.dependency or "").set(sample.value)
                anomaly = self._detector.observe(sample)
                if anomaly is not None:
                    anomalies.append(anomaly)
        for anomaly in anomalies:
            await self._publish(Subjects.anomaly(anomaly.service), anomaly)
            ANOMALY_COUNTER.labels(anomaly.service, str(anomaly.signal)).inc()
            log.info(
                "anomaly_published",
                service=anomaly.service,
                signal=str(anomaly.signal),
                dependency=anomaly.dependency,
                value=anomaly.value,
                baseline=anomaly.baseline,
                zscore=round(anomaly.zscore, 3),
                kind=anomaly.detail.get("threshold_kind"),
            )
        return anomalies

    async def _run_probe(self, name: str, now: datetime) -> list[Sample]:
        async with asyncio.timeout(self._timeout):
            return await self._probes[name](now)

    async def loop(self, interval_sec: float, stop: asyncio.Event) -> None:
        while not stop.is_set():
            started = asyncio.get_running_loop().time()
            try:
                await self.tick()
            except Exception:
                log.error("observer_tick_failed", exc_info=True)
            elapsed = asyncio.get_running_loop().time() - started
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=max(0.0, interval_sec - elapsed))


def build_probes(settings: Settings, topology: Topology, client: httpx.AsyncClient) -> dict[str, Probe]:
    prometheus = PrometheusClient(client, settings.prometheus_url)
    containers = DockerContainerStates(settings.docker_host)
    metrics = MetricsProbe(prometheus, topology)
    health = HealthProbe(client, topology, containers)
    logs = LogsProbe(client, settings.loki_url, topology)
    synthetic = SyntheticProbe(client, settings.gateway_url, topology.gateway)
    return {
        metrics.name: metrics.run,
        health.name: health.run,
        logs.name: logs.run,
        synthetic.name: synthetic.run,
    }


def build_detector(settings: Settings) -> Detector:
    return Detector(
        window_sec=settings.observer_window_sec,
        min_samples=settings.observer_min_samples,
        zscore_threshold=settings.observer_zscore_threshold,
        consecutive=settings.observer_consecutive_breaches,
    )


async def _main(bus: Bus) -> None:
    settings = get_settings()
    topology = Topology.load(settings.topology_path)
    db = Db.from_settings(settings)
    await db.migrate()
    await db.close()
    bus.start_heartbeat()
    stop = asyncio.Event()
    async with httpx.AsyncClient() as client:
        observer = Observer(build_probes(settings, topology, client), build_detector(settings), bus.publish)
        log.info("observer_started", interval_sec=settings.observer_interval_sec, services=topology.service_names)
        try:
            await observer.loop(settings.observer_interval_sec, stop)
        finally:
            stop.set()


def run() -> None:
    settings = get_settings()
    configure_logging(AGENT, settings.log_level)
    if settings.metrics_port:
        start_http_server(settings.metrics_port)
    asyncio.run(run_agent(AGENT, _main, settings=settings))


if __name__ == "__main__":
    run()
