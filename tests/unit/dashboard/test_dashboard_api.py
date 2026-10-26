from uuid import uuid4

import httpx
import pytest
from httpx import ASGITransport

from argus.dashboard.api import create_app
from argus.shared.bus import Subjects
from argus.shared.models import Decision, SafetyDecision, State

from .conftest import FakeBus, FakeDb, make_incident, make_repos


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://argus") as c:
        yield c


async def test_system_routes(client):
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    ready = await client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json() == {"db": True, "nats": True}
    metrics = await client.get("/metrics")
    assert metrics.status_code == 200
    assert b"python_info" in metrics.content or b"# HELP" in metrics.content


async def test_readyz_fails_when_dependencies_down(topology, settings, incident):
    app = create_app(FakeDb(ping=False), FakeBus(connected=False), topology, settings, repos=make_repos([incident]))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://argus") as c:
        response = await c.get("/readyz")
    assert response.status_code == 503
    assert response.json()["detail"] == {"db": False, "nats": False}


async def test_api_health_lists_agents(client):
    body = (await client.get("/api/health")).json()
    assert body["status"] == "ok"
    assert body["agents"][0]["agent"] == "observer"
    assert body["agents"][0]["healthy"] is True


async def test_list_incidents_and_filter(client, incident):
    rows = (await client.get("/api/incidents")).json()
    assert rows[0]["id"] == str(incident.id)
    assert rows[0]["state"] == "proposed"
    assert (await client.get("/api/incidents?state=closed")).json() == []
    assert (await client.get("/api/incidents?state=bogus")).status_code == 422


async def test_get_incident_detail(client, incident):
    body = (await client.get(f"/api/incidents/{incident.id}")).json()
    assert body["incident"]["service"] == "orders"
    assert body["events"][0]["to_state"] == "detected"
    assert body["anomalies"][0]["signal"] == "cpu_rate"
    assert body["proposal"]["runbook_id"] == "clear_fault"
    assert body["executions"] == []


async def test_get_incident_404(client):
    assert (await client.get(f"/api/incidents/{uuid4()}")).status_code == 404
    assert (await client.get("/api/incidents/not-a-uuid")).status_code == 422


async def test_pending_proposals(client, incident):
    rows = (await client.get("/api/proposals/pending")).json()
    assert rows[0]["incident_id"] == str(incident.id)
    assert rows[0]["decision"] == "needs_human"


async def test_approve_publishes_human_decision(client, bus, incident):
    response = await client.post(f"/api/incidents/{incident.id}/approve", json={"by": "krishna"})
    assert response.status_code == 202
    assert response.json()["decision"] == "approve"
    subject, message = bus.published[0]
    assert subject == Subjects.INCIDENT_DECISION
    assert isinstance(message, SafetyDecision)
    assert message.decision is Decision.approve
    assert message.decided_by == "human:krishna"
    assert message.blast_radius == 0.33
    assert message.impacted == ["api-gateway", "orders"]
    assert message.incident_id == incident.id


async def test_reject_publishes_deny_with_reason(client, bus, incident):
    response = await client.post(f"/api/incidents/{incident.id}/reject", json={"by": "ops", "reason": "not now"})
    assert response.status_code == 202
    message = bus.published[0][1]
    assert message.decision is Decision.deny
    assert message.reason == "not now"


async def test_decision_validation_and_404(client, bus):
    assert (await client.post(f"/api/incidents/{uuid4()}/approve", json={"by": "x"})).status_code == 404
    assert (await client.post(f"/api/incidents/{uuid4()}/approve", json={})).status_code == 422
    assert bus.published == []


async def test_decision_conflicts(topology, settings, bus):
    closed = make_incident(State.closed)
    app = create_app(FakeDb(), bus, topology, settings, repos=make_repos([closed], None))
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://argus") as c:
        no_proposal = await c.post(f"/api/incidents/{closed.id}/approve", json={"by": "x"})
    assert no_proposal.status_code == 409
    proposed_but_closed = make_incident(State.closed)
    app = create_app(
        FakeDb(),
        bus,
        topology,
        settings,
        repos=make_repos([proposed_but_closed], {"runbook_id": "clear_fault", "impacted": []}),
    )
    async with httpx.AsyncClient(transport=ASGITransport(app=app), base_url="http://argus") as c:
        wrong_state = await c.post(f"/api/incidents/{proposed_but_closed.id}/reject", json={"by": "x"})
    assert wrong_state.status_code == 409
    assert bus.published == []


async def test_stats(client):
    body = (await client.get("/api/stats")).json()
    assert body["by_state"]["closed"] == 3
    assert body["mttd_sec"] == 6.5
    assert isinstance(body["since"], str)


async def test_topology(client):
    body = (await client.get("/api/topology")).json()
    assert body["gateway"] == "api-gateway"
    assert body["services"]["orders"]["blast_radius"] == 0.333
    assert {"from": "api-gateway", "to": "orders"} in body["edges"]
    assert "postgres" in body["banned"]


async def test_postmortem_route(client, settings, incident):
    assert (await client.get(f"/api/postmortems/{incident.id}")).status_code == 404
    (settings.postmortem_dir / f"{incident.id}.md").write_text("# PM\n", encoding="utf-8")
    response = await client.get(f"/api/postmortems/{incident.id}")
    assert response.status_code == 200
    assert response.text == "# PM\n"
    assert response.headers["content-type"].startswith("text/markdown")


async def test_static_index_and_assets(client):
    index = await client.get("/")
    assert index.status_code == 200
    assert "<title>ARGUS</title>" in index.text
    assert 'src="/static/app.js"' in index.text
    assert (await client.get("/static/app.js")).status_code == 200
    assert (await client.get("/static/styles.css")).status_code == 200


async def test_openapi_lists_routes(client):
    paths = (await client.get("/api/openapi.json")).json()["paths"]
    for route in (
        "/api/incidents",
        "/api/incidents/{incident_id}",
        "/api/proposals/pending",
        "/api/stats",
        "/api/topology",
    ):
        assert route in paths
