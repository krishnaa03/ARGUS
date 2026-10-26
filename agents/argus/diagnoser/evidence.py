import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field

from argus.shared.bus import Bus, Subjects
from argus.shared.db import AnomalyRepo, Db
from argus.shared.logging import get_logger
from argus.shared.models import MemoryHit, MemoryQuery, MemoryReply, utcnow
from argus.shared.settings import Settings
from argus.shared.topology import Topology

log = get_logger(__name__)

RUNBOOK_IDS: tuple[str, ...] = ("restart_container", "clear_fault", "reset_proxy", "scale_noop")
EVIDENCE_WINDOW = timedelta(minutes=5)
PROM_STEP_SEC = 15
LOKI_LIMIT = 200
HEALTH_TIMEOUT = 2.0

ContainerStateLookup = Callable[[str], Awaitable[str]]

METRIC_QUERIES: dict[str, str] = {
    "error_rate": (
        'sum(rate(http_requests_total{service="$S",status=~"5.."}[1m])) '
        '/ clamp_min(sum(rate(http_requests_total{service="$S"}[1m])), 1e-9)'
    ),
    "latency_p95": (
        'histogram_quantile(0.95, sum(rate(http_request_duration_seconds_bucket{service="$S"}[1m])) by (le))'
    ),
    "cpu_rate": 'rate(process_cpu_seconds_total{service="$S"}[1m])',
    "rss": 'process_resident_memory_bytes{service="$S"}',
    "dependency_latency": (
        'histogram_quantile(0.95, sum(rate(downstream_request_duration_seconds_bucket{service="$S"}[1m])) '
        "by (le, dependency))"
    ),
    "dependency_errors": 'sum(rate(downstream_requests_total{service="$S",outcome="error"}[1m])) by (dependency)',
}


class AnomalySummary(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    service: str
    signal: str
    dependency: str | None = None
    value: float
    baseline: float
    zscore: float
    monotonic: bool = False
    first_breach_at: datetime
    detected_at: datetime

    @property
    def signal_key(self) -> str:
        return f"{self.signal}:{self.dependency}" if self.dependency else self.signal


class MetricSeries(BaseModel):
    name: str
    service: str
    dependency: str | None = None
    points: list[tuple[float, float]] = Field(default_factory=list)

    @property
    def first(self) -> float | None:
        return self.points[0][1] if self.points else None

    @property
    def last(self) -> float | None:
        return self.points[-1][1] if self.points else None

    @property
    def peak(self) -> float | None:
        return max(v for _, v in self.points) if self.points else None


class HealthStatus(BaseModel):
    service: str
    healthy: bool
    container_state: str = "unknown"


class Evidence(BaseModel):
    incident_id: UUID
    service: str
    window_start: datetime
    window_end: datetime
    anomalies: list[AnomalySummary] = Field(default_factory=list)
    neighbourhood_anomalies: list[AnomalySummary] = Field(default_factory=list)
    metrics: list[MetricSeries] = Field(default_factory=list)
    error_logs: list[str] = Field(default_factory=list)
    health: dict[str, HealthStatus] = Field(default_factory=dict)
    callers: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    proxies: dict[str, str] = Field(default_factory=dict)
    memory_hits: list[MemoryHit] = Field(default_factory=list)
    observed_signals: list[str] = Field(default_factory=list)
    first_anomaly_ts: dict[str, datetime] = Field(default_factory=dict)
    runbook_ids: list[str] = Field(default_factory=lambda: list(RUNBOOK_IDS))

    def series(self, name: str, service: str | None = None, dependency: str | None = None) -> MetricSeries | None:
        target = service or self.service
        for item in self.metrics:
            if item.name == name and item.service == target and item.dependency == dependency:
                return item
        return None

    def own_signal_keys(self) -> set[str]:
        return {a.signal_key for a in self.anomalies}

    def anomalies_of(self, service: str) -> list[AnomalySummary]:
        return [a for a in self.neighbourhood_anomalies if a.service == service]

    def health_of(self, service: str) -> HealthStatus:
        return self.health.get(service, HealthStatus(service=service, healthy=True))

    def summary_text(self) -> str:
        signals = ", ".join(sorted(self.observed_signals)) or "no signals"
        unhealthy = [s for s, h in self.health.items() if not h.healthy]
        parts = [f"service {self.service}", f"signals {signals}"]
        if unhealthy:
            parts.append(f"unhealthy {', '.join(sorted(unhealthy))}")
        return "; ".join(parts)

    def compact(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "window": [self.window_start.isoformat(), self.window_end.isoformat()],
            "anomalies": [
                {
                    "service": a.service,
                    "signal": a.signal_key,
                    "value": round(a.value, 4),
                    "baseline": round(a.baseline, 4),
                    "zscore": round(a.zscore, 2),
                    "monotonic": a.monotonic,
                    "first_breach_at": a.first_breach_at.isoformat(),
                }
                for a in self.neighbourhood_anomalies
            ],
            "metrics": [
                {
                    "name": m.name,
                    "service": m.service,
                    "dependency": m.dependency,
                    "first": m.first,
                    "last": m.last,
                    "peak": m.peak,
                }
                for m in self.metrics
            ],
            "health": {s: {"healthy": h.healthy, "container": h.container_state} for s, h in self.health.items()},
            "topology": {"callers": self.callers, "dependencies": self.dependencies, "proxies": self.proxies},
            "error_logs": self.error_logs[:20],
            "similar_incidents": [
                {
                    "service": h.service,
                    "cause_class": h.cause_class,
                    "runbook_id": h.runbook_id,
                    "outcome": h.outcome,
                    "similarity": round(h.similarity, 3),
                }
                for h in self.memory_hits
            ],
            "observed_signals": self.observed_signals,
            "first_anomaly_ts": {k: v.isoformat() for k, v in self.first_anomaly_ts.items()},
        }


class EvidenceBuilder:
    def __init__(
        self,
        settings: Settings,
        topology: Topology,
        db: Db,
        *,
        http: httpx.AsyncClient,
        bus: Bus | None = None,
        container_state: ContainerStateLookup | None = None,
    ) -> None:
        self.settings = settings
        self.topology = topology
        self.db = db
        self.http = http
        self.bus = bus
        self.container_state = container_state
        self.anomalies = AnomalyRepo(db)

    async def build(self, incident_id: UUID, service: str, *, now: datetime | None = None) -> Evidence:
        end = now or utcnow()
        start = end - EVIDENCE_WINDOW
        node = self.topology.services[service]
        neighbours = sorted(self.topology.neighbourhood(service))
        dependencies = sorted(self.topology.direct_dependencies_of(service))
        own, nearby = await self._anomalies(incident_id, service, neighbours, start)
        metrics_task = self._metrics(service, dependencies, start, end)
        logs_task = self._logs(service, start, end)
        health_task = self._health(neighbours)
        metrics, logs, health = await asyncio.gather(metrics_task, logs_task, health_task)
        observed = sorted({a.signal_key for a in own})
        first_ts: dict[str, datetime] = {}
        for item in nearby:
            current = first_ts.get(item.service)
            if current is None or item.first_breach_at < current:
                first_ts[item.service] = item.first_breach_at
        evidence = Evidence(
            incident_id=incident_id,
            service=service,
            window_start=start,
            window_end=end,
            anomalies=own,
            neighbourhood_anomalies=nearby,
            metrics=metrics,
            error_logs=logs,
            health=health,
            callers=sorted(self.topology.direct_callers_of(service)),
            dependencies=dependencies,
            proxies=dict(node.downstream_proxies),
            observed_signals=observed,
            first_anomaly_ts=first_ts,
        )
        evidence.memory_hits = await self._memory(service, evidence.summary_text())
        return evidence

    async def _anomalies(
        self, incident_id: UUID, service: str, neighbours: list[str], start: datetime
    ) -> tuple[list[AnomalySummary], list[AnomalySummary]]:
        async with self.db.connection() as conn:
            own_rows = await self.anomalies.for_incident(conn, incident_id)
            nearby_rows: list[dict[str, Any]] = []
            for name in dict.fromkeys([service, *neighbours]):
                if name in self.topology.services:
                    nearby_rows.extend(await self.anomalies.for_service_since(conn, name, start))
        own = [AnomalySummary.model_validate(r) for r in own_rows]
        seen = {a.id for a in own}
        nearby = list(own)
        for row in nearby_rows:
            item = AnomalySummary.model_validate(row)
            if item.id not in seen:
                seen.add(item.id)
                nearby.append(item)
        nearby.sort(key=lambda a: a.first_breach_at)
        return own, nearby

    async def _metrics(
        self, service: str, dependencies: list[str], start: datetime, end: datetime
    ) -> list[MetricSeries]:
        targets = [service, *[d for d in dependencies if d in self.topology.services]]
        tasks = [
            self._query_range(name, query, target, start, end)
            for target in targets
            for name, query in METRIC_QUERIES.items()
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        series: list[MetricSeries] = []
        for result in results:
            if isinstance(result, BaseException):
                log.warning("prometheus_query_failed", error=str(result))
                continue
            series.extend(result)
        return series

    async def _query_range(
        self, name: str, query: str, service: str, start: datetime, end: datetime
    ) -> list[MetricSeries]:
        params = {
            "query": query.replace("$S", service),
            "start": f"{start.timestamp():.3f}",
            "end": f"{end.timestamp():.3f}",
            "step": str(PROM_STEP_SEC),
        }
        response = await self.http.get(f"{self.settings.prometheus_url}/api/v1/query_range", params=params, timeout=5.0)
        response.raise_for_status()
        body = response.json()
        out: list[MetricSeries] = []
        for item in body.get("data", {}).get("result", []):
            points = [(float(ts), float(v)) for ts, v in item.get("values", []) if v not in ("NaN", "+Inf", "-Inf")]
            dependency = item.get("metric", {}).get("dependency")
            out.append(MetricSeries(name=name, service=service, dependency=dependency, points=points))
        return out

    async def _logs(self, service: str, start: datetime, end: datetime) -> list[str]:
        params = {
            "query": f'{{service="{service}"}} | json | level="error"',
            "start": str(int(start.timestamp() * 1e9)),
            "end": str(int(end.timestamp() * 1e9)),
            "limit": str(LOKI_LIMIT),
            "direction": "backward",
        }
        try:
            response = await self.http.get(
                f"{self.settings.loki_url}/loki/api/v1/query_range", params=params, timeout=5.0
            )
            response.raise_for_status()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("loki_query_failed", error=str(exc))
            return []
        lines: list[str] = []
        for stream in response.json().get("data", {}).get("result", []):
            lines.extend(str(entry[1]) for entry in stream.get("values", []))
        return lines[:LOKI_LIMIT]

    async def _health(self, services: list[str]) -> dict[str, HealthStatus]:
        checks = [self._health_one(s) for s in services if s in self.topology.services]
        results = await asyncio.gather(*checks)
        return {status.service: status for status in results}

    async def _health_one(self, service: str) -> HealthStatus:
        node = self.topology.services[service]
        healthy = False
        try:
            response = await self.http.get(f"{node.url}/healthz", timeout=HEALTH_TIMEOUT)
            healthy = response.status_code < 400
        except httpx.HTTPError:
            healthy = False
        state = "unknown"
        if self.container_state is not None:
            try:
                state = await self.container_state(node.container)
            except Exception as exc:
                log.warning("container_state_failed", container=node.container, error=str(exc))
        return HealthStatus(service=service, healthy=healthy, container_state=state)

    async def _memory(self, service: str, text: str) -> list[MemoryHit]:
        if not self.settings.argus_memory_enabled or self.bus is None:
            return []
        raw = await self.bus.request(Subjects.MEMORY_QUERY, MemoryQuery(service=service, text=text, k=3), timeout=2.0)
        if not raw:
            return []
        try:
            reply = MemoryReply.model_validate_json(raw)
        except ValueError:
            log.warning("memory_reply_invalid")
            return []
        return reply.hits


async def docker_container_state(container: str, *, docker_host: str) -> str:
    import aiodocker

    client = aiodocker.Docker(url=docker_host)
    try:
        info = await client.containers.container(container).show()
    except aiodocker.exceptions.DockerError:
        return "missing"
    finally:
        await client.close()
    state = info.get("State", {})
    return str(state.get("Status", "unknown"))
