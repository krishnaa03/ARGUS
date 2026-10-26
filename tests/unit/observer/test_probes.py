from datetime import UTC, datetime

import httpx
import pytest
import respx

from argus.observer.probes.health import HealthProbe
from argus.observer.probes.logs import LogsProbe
from argus.observer.probes.metrics import MetricsProbe
from argus.observer.probes.prometheus import PrometheusClient
from argus.observer.probes.synthetic import SyntheticProbe
from argus.shared.models import Signal

NOW = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)
PROM = "http://prom:9090"
LOKI = "http://loki:3100"


def vector(*items):
    return {
        "status": "success",
        "data": {"resultType": "vector", "result": [{"metric": m, "value": [1.0, str(v)]} for m, v in items]},
    }


class FakeContainers:
    def __init__(self, states):
        self._states = states

    async def states(self, names):
        return {n: self._states.get(n, "missing") for n in names}


@pytest.fixture
async def client():
    async with httpx.AsyncClient() as c:
        yield c


@respx.mock
async def test_metrics_probe_parses_scalars_and_dependencies(client, topology):
    def responder(request):
        q = request.url.params["query"]
        if "http_requests_total" in q and 'status=~"5.."' in q:
            return httpx.Response(200, json=vector(({}, 0.12)))
        if "http_request_duration_seconds_bucket" in q:
            return httpx.Response(200, json=vector(({}, "NaN")))
        if "process_cpu_seconds_total" in q:
            return httpx.Response(200, json=vector(({}, 0.3)))
        if "process_resident_memory_bytes" in q:
            return httpx.Response(200, json=vector(({}, 1e8)))
        if "downstream_request_duration_seconds_bucket" in q:
            return httpx.Response(200, json=vector(({"dependency": "inventory"}, 0.05)))
        if "downstream_requests_total" in q:
            return httpx.Response(200, json=vector())
        return httpx.Response(500)

    respx.get(f"{PROM}/api/v1/query").mock(side_effect=responder)
    probe = MetricsProbe(PrometheusClient(client, PROM), topology)
    samples = await probe.run(NOW)
    by = {(s.service, s.signal, s.dependency): s.value for s in samples}
    assert by[("orders", Signal.error_rate, None)] == 0.12
    assert ("orders", Signal.latency_p95, None) not in by
    assert by[("orders", Signal.cpu_rate, None)] == 0.3
    assert by[("orders", Signal.rss, None)] == 1e8
    assert by[("orders", Signal.dependency_latency, "inventory")] == 0.05
    assert ("orders", Signal.dependency_latency, "payments") not in by
    assert by[("orders", Signal.dependency_errors, "inventory")] == 0.0
    assert by[("orders", Signal.dependency_errors, "payments")] == 0.0


@respx.mock
async def test_metrics_probe_survives_prometheus_outage(client, topology):
    respx.get(f"{PROM}/api/v1/query").mock(return_value=httpx.Response(503))
    probe = MetricsProbe(PrometheusClient(client, PROM), topology)
    assert await probe.run(NOW) == []


@respx.mock
async def test_prometheus_client_rejects_error_status(client):
    respx.get(f"{PROM}/api/v1/query").mock(return_value=httpx.Response(200, json={"status": "error", "error": "bad"}))
    with pytest.raises(RuntimeError):
        await PrometheusClient(client, PROM).query("up")


@respx.mock
async def test_health_probe_marks_failures_and_container_state(client, topology):
    respx.get("http://api-gateway:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(503))
    respx.get("http://inventory:8080/healthz").mock(side_effect=httpx.ConnectError("down"))
    respx.get("http://payments:8080/healthz").mock(return_value=httpx.Response(200))
    containers = FakeContainers(
        {"argus-api-gateway": "running", "argus-orders": "running", "argus-payments": "running"}
    )
    samples = await HealthProbe(client, topology, containers).run(NOW)
    by = {(s.service, s.signal): s.value for s in samples}
    assert by[("api-gateway", Signal.health)] == 0.0
    assert by[("orders", Signal.health)] == 1.0
    assert by[("inventory", Signal.health)] == 1.0
    assert by[("inventory", Signal.container_down)] == 1.0
    assert by[("orders", Signal.container_down)] == 0.0


@respx.mock
async def test_health_probe_without_docker_emits_no_container_signal(client, topology):
    respx.get(url__regex=r".*/healthz").mock(return_value=httpx.Response(200))
    samples = await HealthProbe(client, topology, None).run(NOW)
    assert all(s.signal is Signal.health for s in samples)
    assert len(samples) == len(topology.service_names)


@respx.mock
async def test_logs_probe_counts_errors(client, topology):
    def responder(request):
        q = request.url.params["query"]
        if 'service="orders"' in q:
            return httpx.Response(200, json=vector(({}, 7)))
        return httpx.Response(200, json=vector())

    respx.get(f"{LOKI}/loki/api/v1/query").mock(side_effect=responder)
    samples = await LogsProbe(client, LOKI, topology).run(NOW)
    by = {s.service: s.value for s in samples}
    assert by["orders"] == 7.0
    assert by["payments"] == 0.0
    assert all(s.signal is Signal.log_errors for s in samples)


@respx.mock
async def test_logs_probe_skips_service_on_error(client, topology):
    respx.get(f"{LOKI}/loki/api/v1/query").mock(return_value=httpx.Response(500))
    assert await LogsProbe(client, LOKI, topology).run(NOW) == []


@respx.mock
async def test_synthetic_probe_success(client):
    respx.post("http://gw/orders").mock(return_value=httpx.Response(201, json={"id": "o-1"}))
    respx.get("http://gw/orders/o-1").mock(return_value=httpx.Response(200, json={"id": "o-1"}))
    [sample] = await SyntheticProbe(client, "http://gw", "api-gateway").run(NOW)
    assert sample.failed is False
    assert sample.signal is Signal.synthetic
    assert sample.service == "api-gateway"
    assert sample.value >= 0


@respx.mock
@pytest.mark.parametrize("mode", ["post_500", "no_id", "get_500", "exception"])
async def test_synthetic_probe_failure_marker(client, mode):
    if mode == "post_500":
        respx.post("http://gw/orders").mock(return_value=httpx.Response(500))
    elif mode == "no_id":
        respx.post("http://gw/orders").mock(return_value=httpx.Response(201, json={}))
    elif mode == "get_500":
        respx.post("http://gw/orders").mock(return_value=httpx.Response(201, json={"id": "o-1"}))
        respx.get("http://gw/orders/o-1").mock(return_value=httpx.Response(500))
    else:
        respx.post("http://gw/orders").mock(side_effect=httpx.ReadTimeout("slow"))
    [sample] = await SyntheticProbe(client, "http://gw", "api-gateway").run(NOW)
    assert sample.failed is True
    assert sample.value == 1.0
