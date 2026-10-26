import httpx
import respx

from argus.remediator.verify import VERIFY_BUDGET_SEC, Verifier, plan_probes
from argus.shared.settings import Settings

from .conftest import FakeClock

PROM = "http://localhost:9090/api/v1/query"


def prom_payload(value: float | None):
    result = [] if value is None else [{"metric": {}, "value": [1.0, str(value)]}]
    return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})


def make_verifier(topology, settings, http):
    clock = FakeClock()
    return Verifier(topology, settings, http, sleep=clock.sleep, clock=clock), clock


def test_plan_probes_caps_to_budget(runbooks, settings):
    assert plan_probes(runbooks.get("clear_fault"), settings) == (3, 5.0)
    assert plan_probes(runbooks.get("scale_noop"), settings) == (1, 0.0)
    wide = Settings(_env_file=None, verify_probes=10, verify_probe_interval_sec=30)
    probes, interval = plan_probes(runbooks.get("clear_fault"), wide)
    assert probes == 3
    assert (probes - 1) * interval <= VERIFY_BUDGET_SEC


@respx.mock
async def test_verify_success(topology, settings, http, runbooks):
    health = respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get(PROM).mock(return_value=prom_payload(0.01))
    verifier, clock = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert result.ok
    assert result.probes_ok == 3
    assert result.error_rate == 0.01
    assert health.call_count == 3
    assert clock.sleeps == [5.0, 5.0]


@respx.mock
async def test_verify_fails_on_health(topology, settings, http, runbooks):
    respx.get("http://orders:8080/healthz").mock(side_effect=[httpx.Response(200), httpx.Response(500)])
    prom = respx.get(PROM).mock(return_value=prom_payload(0.0))
    verifier, _ = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert not result.ok
    assert result.reason == "health_probe_failed"
    assert result.probes_ok == 1
    assert not prom.called


@respx.mock
async def test_verify_fails_on_error_rate(topology, settings, http, runbooks):
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get(PROM).mock(return_value=prom_payload(0.2))
    verifier, _ = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert not result.ok
    assert result.reason == "error_rate_above_threshold"
    assert result.detail["threshold"] == 0.05


@respx.mock
async def test_empty_prometheus_result_counts_as_zero(topology, settings, http, runbooks):
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get(PROM).mock(return_value=prom_payload(None))
    verifier, _ = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert result.ok
    assert result.error_rate == 0.0


@respx.mock
async def test_prometheus_down_is_a_failure(topology, settings, http, runbooks):
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get(PROM).mock(side_effect=httpx.ConnectError("down"))
    verifier, _ = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert not result.ok
    assert result.reason == "error_rate_unavailable"


@respx.mock
async def test_wall_time_cap(topology, settings, http, runbooks):
    verifier, clock = make_verifier(topology, settings, http)

    def slow(request):
        clock.now += 9.0
        return httpx.Response(200)

    respx.get("http://orders:8080/healthz").mock(side_effect=slow)
    respx.get(PROM).mock(return_value=prom_payload(0.0))
    result = await verifier.verify(runbooks.get("clear_fault"), "orders")
    assert not result.ok
    assert result.reason == "verify_budget_exceeded"


async def test_unknown_target(topology, settings, http, runbooks):
    verifier, _ = make_verifier(topology, settings, http)
    result = await verifier.verify(runbooks.get("clear_fault"), "redis")
    assert not result.ok
