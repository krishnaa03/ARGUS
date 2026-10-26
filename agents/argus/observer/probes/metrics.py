import asyncio
from datetime import datetime

from argus.observer.detector import Sample
from argus.observer.probes.prometheus import PrometheusClient
from argus.shared.logging import get_logger
from argus.shared.models import Signal
from argus.shared.topology import Topology

log = get_logger(__name__)
_FAILED = float("nan")


def error_rate_query(service: str) -> str:
    return (
        f'sum(rate(http_requests_total{{service="{service}",status=~"5.."}}[1m])) / '
        f'clamp_min(sum(rate(http_requests_total{{service="{service}"}}[1m])), 1e-9)'
    )


def latency_p95_query(service: str) -> str:
    return (
        f'histogram_quantile(0.95, sum(rate(http_request_duration_seconds_bucket{{service="{service}"}}[1m])) by (le))'
    )


def cpu_rate_query(service: str) -> str:
    return f'rate(process_cpu_seconds_total{{service="{service}"}}[1m])'


def rss_query(service: str) -> str:
    return f'process_resident_memory_bytes{{service="{service}"}}'


def dependency_latency_query(service: str) -> str:
    return (
        f"histogram_quantile(0.95, sum(rate(downstream_request_duration_seconds_bucket"
        f'{{service="{service}"}}[1m])) by (le, dependency))'
    )


def dependency_errors_query(service: str) -> str:
    return f'sum(rate(downstream_requests_total{{service="{service}",outcome="error"}}[1m])) by (dependency)'


class MetricsProbe:
    name = "metrics"

    def __init__(self, prometheus: PrometheusClient, topology: Topology) -> None:
        self._prom = prometheus
        self._topology = topology

    async def run(self, now: datetime) -> list[Sample]:
        tasks = [self._service(service, now) for service in self._topology.service_names]
        groups = await asyncio.gather(*tasks, return_exceptions=True)
        samples: list[Sample] = []
        for service, group in zip(self._topology.service_names, groups, strict=True):
            if isinstance(group, BaseException):
                log.warning("metrics_probe_failed", service=service, error=str(group))
                continue
            samples.extend(group)
        return samples

    async def _service(self, service: str, now: datetime) -> list[Sample]:
        scalar_specs: list[tuple[Signal, str, bool]] = [
            (Signal.error_rate, error_rate_query(service), True),
            (Signal.latency_p95, latency_p95_query(service), False),
            (Signal.cpu_rate, cpu_rate_query(service), False),
            (Signal.rss, rss_query(service), False),
        ]
        label_specs: list[tuple[Signal, str, bool]] = [
            (Signal.dependency_latency, dependency_latency_query(service), False),
            (Signal.dependency_errors, dependency_errors_query(service), True),
        ]
        scalars = await asyncio.gather(*(self._scalar(q) for _, q, _ in scalar_specs))
        labelled = await asyncio.gather(*(self._labelled(q) for _, q, _ in label_specs))
        samples: list[Sample] = []
        for (signal, _, empty_is_zero), result in zip(scalar_specs, scalars, strict=True):
            if result is _FAILED:
                log.warning("metrics_query_failed", service=service, signal=str(signal))
                continue
            value = result if result is not None else (0.0 if empty_is_zero else None)
            if value is not None:
                samples.append(Sample(service, signal, value, now))
        dependencies = self._topology.services[service].depends_on
        for (signal, _, empty_is_zero), mapping in zip(label_specs, labelled, strict=True):
            if mapping is None:
                log.warning("metrics_query_failed", service=service, signal=str(signal))
                continue
            for dependency in dependencies:
                value = mapping.get(dependency)
                if value is None and empty_is_zero:
                    value = 0.0
                if value is not None:
                    samples.append(Sample(service, signal, value, now, dependency=dependency))
        return samples

    async def _scalar(self, promql: str) -> float | None:
        try:
            return await self._prom.scalar(promql)
        except Exception as exc:
            log.debug("prometheus_query_error", query=promql, error=str(exc))
            return _FAILED

    async def _labelled(self, promql: str) -> dict[str, float] | None:
        try:
            return await self._prom.by_label(promql, "dependency")
        except Exception as exc:
            log.debug("prometheus_query_error", query=promql, error=str(exc))
            return None
