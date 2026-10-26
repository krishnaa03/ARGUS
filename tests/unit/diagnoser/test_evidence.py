import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import respx

from argus.diagnoser.evidence import EvidenceBuilder
from argus.shared.models import CauseClass, MemoryHit, MemoryReply, Outcome, Severity

NOW = datetime(2026, 10, 27, 10, 0, tzinfo=UTC)


class FakeConn:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None


class FakeDb:
    def connection(self):
        return FakeConn()


class FakeAnomalyRepo:
    def __init__(self, own, nearby):
        self.own = own
        self.nearby = nearby

    async def for_incident(self, conn, incident_id):
        return self.own

    async def for_service_since(self, conn, service, since):
        return [r for r in self.nearby if r["service"] == service]


class FakeBus:
    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    async def request(self, subject, payload, *, timeout=2.0):
        self.requests.append((subject, payload))
        return self.reply


def row(service, signal, dependency=None, offset=0, value=1.0):
    return {
        "id": uuid4(),
        "incident_id": None,
        "service": service,
        "signal": signal,
        "dependency": dependency,
        "value": value,
        "baseline": 0.0,
        "zscore": 5.0,
        "monotonic": False,
        "first_breach_at": NOW.replace(second=offset),
        "detected_at": NOW.replace(second=offset + 5),
        "detail": {},
    }


def prom_payload(values, dependency=None):
    metric = {"dependency": dependency} if dependency else {}
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [{"metric": metric, "values": [[1.0 + i, str(v)] for i, v in enumerate(values)]}],
        },
    }


async def build(settings, topology, *, bus=None, container_state=None, reply=None):
    own = [row("orders", "error_rate", value=0.5), row("orders", "dependency_errors", dependency="postgres", offset=1)]
    nearby = [*own, row("api-gateway", "error_rate", offset=7)]
    async with httpx.AsyncClient() as http:
        builder = EvidenceBuilder(settings, topology, FakeDb(), http=http, bus=bus, container_state=container_state)
        builder.anomalies = FakeAnomalyRepo(own, nearby)
        return await builder.build(uuid4(), "orders", now=NOW)


@respx.mock
async def test_builder_collects_metrics_logs_health_and_memory(settings, topology):
    respx.get("http://prom.test/api/v1/query_range").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json=prom_payload(
                [1, 2, 3], dependency="postgres" if "dependency" in request.url.params["query"] else None
            ),
        )
    )
    respx.get("http://loki.test/loki/api/v1/query_range").mock(
        return_value=httpx.Response(
            200, json={"data": {"result": [{"values": [["1", json.dumps({"level": "error", "msg": "boom"})]]}]}}
        )
    )
    respx.get("http://orders:8080/healthz").mock(return_value=httpx.Response(503))
    respx.get("http://api-gateway:8080/healthz").mock(return_value=httpx.Response(200))
    respx.get("http://inventory:8080/healthz").mock(side_effect=httpx.ConnectError("down"))
    respx.get("http://payments:8080/healthz").mock(return_value=httpx.Response(200))

    async def state(container: str) -> str:
        return "exited" if container == "argus-orders" else "running"

    hit = MemoryHit(
        incident_id=uuid4(),
        similarity=0.93,
        service="orders",
        cause_class=CauseClass.dependency_outage,
        runbook_id="reset_proxy",
        outcome=Outcome.resolved,
        severity=Severity.sev2,
        opened_at=NOW,
        postmortem_path="p.md",
    )
    bus = FakeBus(MemoryReply(hits=[hit]).model_dump_json().encode())
    ev = await build(settings, topology, bus=bus, container_state=state)
    assert ev.service == "orders"
    assert ev.observed_signals == ["dependency_errors:postgres", "error_rate"]
    assert set(ev.first_anomaly_ts) == {"orders", "api-gateway"}
    assert ev.first_anomaly_ts["orders"] < ev.first_anomaly_ts["api-gateway"]
    assert ev.health["orders"].healthy is False
    assert ev.health["orders"].container_state == "exited"
    assert ev.health["inventory"].healthy is False
    assert ev.health["api-gateway"].container_state == "running"
    assert ev.error_logs == [json.dumps({"level": "error", "msg": "boom"})]
    assert ev.series("error_rate") is not None
    assert ev.series("error_rate").points[-1][1] == 3
    assert ev.series("dependency_latency", dependency="postgres") is not None
    assert ev.series("rss", "inventory") is not None
    assert ev.memory_hits == [hit]
    assert ev.dependencies == ["inventory", "payments", "postgres"]
    assert ev.callers == ["api-gateway"]
    assert ev.proxies["postgres"] == "orders_postgres"
    assert bus.requests[0][0] == "argus.memory.query"
    compact = ev.compact()
    assert compact["service"] == "orders"
    assert compact["similar_incidents"][0]["cause_class"] == "dependency_outage"
    assert "signals" in ev.summary_text()


@respx.mock
async def test_builder_degrades_when_backends_fail(settings, topology):
    respx.get("http://prom.test/api/v1/query_range").mock(return_value=httpx.Response(500))
    respx.get("http://loki.test/loki/api/v1/query_range").mock(side_effect=httpx.ConnectError("no loki"))
    respx.get(url__regex=r"http://.*:8080/healthz").mock(return_value=httpx.Response(200))

    async def broken(container: str) -> str:
        raise RuntimeError("no docker")

    ev = await build(settings, topology, bus=FakeBus(None), container_state=broken)
    assert ev.metrics == []
    assert ev.error_logs == []
    assert ev.health["orders"].container_state == "unknown"
    assert ev.memory_hits == []


@respx.mock
async def test_builder_skips_memory_when_disabled_or_reply_invalid(settings, topology):
    respx.get("http://prom.test/api/v1/query_range").mock(return_value=httpx.Response(200, json=prom_payload([])))
    respx.get("http://loki.test/loki/api/v1/query_range").mock(
        return_value=httpx.Response(200, json={"data": {"result": []}})
    )
    respx.get(url__regex=r"http://.*:8080/healthz").mock(return_value=httpx.Response(200))
    disabled = settings.model_copy(update={"argus_memory_enabled": False})
    bus = FakeBus(b"{}")
    ev = await build(disabled, topology, bus=bus)
    assert bus.requests == []
    assert ev.memory_hits == []
    bus = FakeBus(b"not json")
    ev = await build(settings, topology, bus=bus)
    assert ev.memory_hits == []
