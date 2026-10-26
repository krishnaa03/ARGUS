import httpx
import pytest
import respx

from argus.remediator.executor import HEALTH_WAIT_SEC, ExecutionError, Executor
from argus.shared.settings import Settings

from .conftest import FakeClock, FakeRuntime


def make_executor(topology, settings, http, runtime=None, clock=None):
    clock = clock or FakeClock()
    return Executor(topology, settings, http, runtime or FakeRuntime(), sleep=clock.sleep, clock=clock), clock


@respx.mock
async def test_docker_restart_waits_for_health(topology, settings, http, runbooks):
    route = respx.get("http://orders:8080/healthz").mock(
        side_effect=[httpx.Response(503), httpx.ConnectError("down"), httpx.Response(200)]
    )
    runtime = FakeRuntime()
    executor, clock = make_executor(topology, settings, http, runtime)
    detail = await executor.execute(runbooks.get("restart_container"), "orders")
    assert runtime.restarted == ["argus-orders"]
    assert route.call_count == 3
    assert clock.sleeps == [1.0, 1.0]
    assert detail["container"] == "argus-orders"
    assert detail["healthy_after_sec"] == 2.0


@respx.mock
async def test_docker_restart_gives_up_after_budget(topology, settings, http, runbooks):
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(503))
    executor, clock = make_executor(topology, settings, http)
    with pytest.raises(ExecutionError, match="did not become healthy"):
        await executor.execute(runbooks.get("restart_container"), "orders")
    assert clock.now >= HEALTH_WAIT_SEC


async def test_docker_restart_failure_is_execution_error(topology, settings, http, runbooks):
    executor, _ = make_executor(topology, settings, http, FakeRuntime(fail=True))
    with pytest.raises(ExecutionError, match="docker restart"):
        await executor.execute(runbooks.get("restart_container"), "orders")


@respx.mock
async def test_admin_clear_sends_bearer_token(topology, http, runbooks):
    settings = Settings(_env_file=None, admin_token="s3cret")
    route = respx.delete("http://orders:9090/admin/fault").mock(return_value=httpx.Response(204))
    executor, _ = make_executor(topology, settings, http)
    detail = await executor.execute(runbooks.get("clear_fault"), "orders")
    assert route.calls.last.request.headers["authorization"] == "Bearer s3cret"
    assert detail == {"action": "admin_clear_fault", "status": 204}


@respx.mock
async def test_admin_clear_tolerates_404_but_not_500(topology, settings, http, runbooks):
    respx.delete("http://payments:9090/admin/fault").mock(return_value=httpx.Response(404))
    executor, _ = make_executor(topology, settings, http)
    assert (await executor.execute(runbooks.get("clear_fault"), "payments"))["status"] == 404
    respx.delete("http://payments:9090/admin/fault").mock(return_value=httpx.Response(500))
    with pytest.raises(ExecutionError, match="returned 500"):
        await executor.execute(runbooks.get("clear_fault"), "payments")


@respx.mock
async def test_toxiproxy_reset_deletes_every_toxic_on_every_proxy(topology, settings, http, runbooks):
    base = "http://toxiproxy:8474"
    listings = {
        "orders_inventory": [{"name": "latency_downstream"}],
        "orders_payments": [],
        "orders_postgres": [{"name": "timeout_downstream"}, {"name": "latency_upstream"}],
    }
    deletes = []
    for proxy, toxics in listings.items():
        respx.get(f"{base}/proxies/{proxy}/toxics").mock(return_value=httpx.Response(200, json=toxics))
        for toxic in toxics:
            deletes.append(
                respx.delete(f"{base}/proxies/{proxy}/toxics/{toxic['name']}").mock(return_value=httpx.Response(204))
            )
    executor, _ = make_executor(topology, settings, http)
    detail = await executor.execute(runbooks.get("reset_proxy"), "orders")
    assert all(route.called for route in deletes)
    assert detail["removed"] == {
        "orders_inventory": ["latency_downstream"],
        "orders_payments": [],
        "orders_postgres": ["timeout_downstream", "latency_upstream"],
    }


@respx.mock
async def test_toxiproxy_reset_failure(topology, settings, http, runbooks):
    respx.get("http://toxiproxy:8474/proxies/gateway_orders/toxics").mock(side_effect=httpx.ConnectError("down"))
    executor, _ = make_executor(topology, settings, http)
    with pytest.raises(ExecutionError, match="toxiproxy reset"):
        await executor.execute(runbooks.get("reset_proxy"), "api-gateway")


async def test_noop_runs_without_network(topology, settings, http, runbooks):
    executor, _ = make_executor(topology, settings, http)
    assert await executor.execute(runbooks.get("scale_noop"), "orders") == {"action": "noop"}


async def test_unknown_target_rejected(topology, settings, http, runbooks):
    executor, _ = make_executor(topology, settings, http)
    with pytest.raises(ExecutionError, match="not a remediable service"):
        await executor.execute(runbooks.get("clear_fault"), "postgres")
