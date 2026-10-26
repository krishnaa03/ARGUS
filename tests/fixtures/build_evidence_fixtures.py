import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

from argus.diagnoser.evidence import AnomalySummary, Evidence, HealthStatus, MetricSeries

BASE = datetime(2026, 10, 27, 10, 0, tzinfo=UTC)
INCIDENT = uuid5(NAMESPACE_URL, "argus/fixture/incident")
OUT = Path(__file__).parent / "evidence"


def anomaly(
    service: str,
    signal: str,
    value: float,
    baseline: float,
    *,
    dependency: str | None = None,
    monotonic: bool = False,
    offset: int = 0,
) -> AnomalySummary:
    first = BASE + timedelta(seconds=offset)
    return AnomalySummary(
        id=uuid5(NAMESPACE_URL, f"argus/fixture/{service}/{signal}/{dependency}"),
        service=service,
        signal=signal,
        dependency=dependency,
        value=value,
        baseline=baseline,
        zscore=4.2,
        monotonic=monotonic,
        first_breach_at=first,
        detected_at=first + timedelta(seconds=5),
    )


def series(name: str, service: str, values: list[float], dependency: str | None = None) -> MetricSeries:
    return MetricSeries(
        name=name,
        service=service,
        dependency=dependency,
        points=[(BASE.timestamp() - 300 + i * 15, v) for i, v in enumerate(values)],
    )


def health(service: str, healthy: bool = True, state: str = "running") -> HealthStatus:
    return HealthStatus(service=service, healthy=healthy, container_state=state)


def base(
    service: str,
    own: list[AnomalySummary],
    nearby: list[AnomalySummary] | None = None,
    *,
    metrics: list[MetricSeries] | None = None,
    healths: list[HealthStatus] | None = None,
    logs: list[str] | None = None,
) -> Evidence:
    topology = {
        "api-gateway": ([], ["orders"], {"orders": "gateway_orders"}),
        "orders": (
            ["api-gateway"],
            ["inventory", "payments", "postgres"],
            {"inventory": "orders_inventory", "payments": "orders_payments", "postgres": "orders_postgres"},
        ),
        "inventory": (["orders"], ["redis"], {"redis": "inventory_redis"}),
        "payments": (["orders"], ["postgres"], {"postgres": "payments_postgres"}),
    }
    callers, deps, proxies = topology[service]
    all_nearby = list(own) + list(nearby or [])
    first: dict[str, datetime] = {}
    for a in all_nearby:
        if a.service not in first or a.first_breach_at < first[a.service]:
            first[a.service] = a.first_breach_at
    default_health = [health(s) for s in {service, *callers, *[d for d in deps if d in topology]}]
    merged = {h.service: h for h in default_health}
    for h in healths or []:
        merged[h.service] = h
    return Evidence(
        incident_id=INCIDENT,
        service=service,
        window_start=BASE - timedelta(minutes=5),
        window_end=BASE + timedelta(seconds=20),
        anomalies=own,
        neighbourhood_anomalies=sorted(all_nearby, key=lambda a: a.first_breach_at),
        metrics=metrics or [],
        error_logs=logs or [],
        health=merged,
        callers=callers,
        dependencies=deps,
        proxies=proxies,
        observed_signals=sorted({a.signal_key for a in own}),
        first_anomaly_ts=first,
    )


def fixtures() -> dict[str, Evidence]:
    return {
        "container_kill": base(
            "orders",
            [
                anomaly("orders", "health", 0, 1),
                anomaly("orders", "container_down", 1, 0),
                anomaly("orders", "synthetic", 0, 1, offset=2),
                anomaly("orders", "error_rate", 1.0, 0.0, offset=2),
            ],
            [
                anomaly("api-gateway", "dependency_errors", 20.0, 0.0, dependency="orders", offset=6),
                anomaly("api-gateway", "error_rate", 0.9, 0.0, offset=6),
            ],
            healths=[health("orders", False, "exited")],
            logs=['{"level":"error","msg":"dial tcp: connection refused"}'],
        ),
        "memory_leak": base(
            "orders",
            [anomaly("orders", "rss", 620e6, 80e6, monotonic=True)],
            metrics=[
                series("rss", "orders", [80e6 + i * 30e6 for i in range(20)]),
                series("latency_p95", "orders", [0.05] * 20),
            ],
        ),
        "cpu_spike": base(
            "orders",
            [
                anomaly("orders", "cpu_rate", 1.6, 0.05),
                anomaly("orders", "latency_p95", 1.2, 0.04, offset=3),
                anomaly("orders", "synthetic", 2.5, 0.1, offset=4),
            ],
            metrics=[
                series("cpu_rate", "orders", [0.05] * 10 + [1.6] * 10),
                series("latency_p95", "orders", [0.04] * 10 + [1.2] * 10),
            ],
        ),
        "error_burst": base(
            "orders",
            [
                anomaly("orders", "error_rate", 0.45, 0.0),
                anomaly("orders", "log_errors", 120, 1, offset=4),
                anomaly("orders", "synthetic", 0, 1, offset=5),
            ],
            [anomaly("api-gateway", "error_rate", 0.4, 0.0, offset=8)],
            logs=['{"level":"error","msg":"injected error burst"}'] * 5,
        ),
        "latency_injection": base(
            "orders",
            [
                anomaly("orders", "latency_p95", 1.4, 0.05),
                anomaly("orders", "dependency_latency", 0.9, 0.01, dependency="inventory", offset=0),
                anomaly("orders", "synthetic", 2.0, 0.1, offset=5),
            ],
            [anomaly("api-gateway", "latency_p95", 1.5, 0.08, offset=6)],
            metrics=[
                series("latency_p95", "orders", [0.05] * 10 + [1.4] * 10),
                series("dependency_latency", "orders", [0.01] * 10 + [0.9] * 10, dependency="inventory"),
                series("latency_p95", "inventory", [0.004] * 20),
            ],
        ),
        "dependency_outage": base(
            "orders",
            [
                anomaly("orders", "dependency_errors", 18.0, 0.0, dependency="postgres"),
                anomaly("orders", "error_rate", 0.95, 0.0, offset=2),
                anomaly("orders", "log_errors", 300, 1, offset=3),
                anomaly("orders", "synthetic", 0, 1, offset=4),
            ],
            [anomaly("api-gateway", "error_rate", 0.9, 0.0, offset=7)],
            logs=['{"level":"error","msg":"pq: timeout acquiring connection"}'] * 3,
        ),
        "quiet": base("payments", []),
        "downstream_symptom": base(
            "api-gateway",
            [
                anomaly("api-gateway", "error_rate", 0.9, 0.0, offset=6),
                anomaly("api-gateway", "dependency_errors", 20.0, 0.0, dependency="orders", offset=6),
            ],
            [anomaly("orders", "health", 0, 1), anomaly("orders", "container_down", 1, 0)],
            healths=[health("orders", False, "exited")],
        ),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for name, evidence in fixtures().items():
        (OUT / f"{name}.json").write_text(json.dumps(evidence.model_dump(mode="json"), indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
