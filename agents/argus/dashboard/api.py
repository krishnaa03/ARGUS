from importlib import resources
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, FastAPI, HTTPException, WebSocket
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel, Field

from argus.shared.bus import Bus, Subjects
from argus.shared.db import AnomalyRepo, Db, DiagnosisRepo, ExecutionRepo, IncidentRepo, ProposalRepo
from argus.shared.logging import get_logger
from argus.shared.models import Decision, SafetyDecision, State, utcnow
from argus.shared.settings import Settings
from argus.shared.topology import Topology

from .stats import StatsRepo
from .ws import Hub

AGENT = "dashboard"
log = get_logger(__name__)


class DecisionBody(BaseModel):
    by: str = Field(min_length=1, max_length=80)
    reason: str = Field(default="", max_length=500)


class Repos:
    def __init__(self, db: Db) -> None:
        self.incidents = IncidentRepo(db)
        self.anomalies = AnomalyRepo(db)
        self.diagnoses = DiagnosisRepo(db)
        self.proposals = ProposalRepo(db)
        self.executions = ExecutionRepo(db)
        self.stats = StatsRepo(db)


class Context:
    def __init__(self, db: Db, bus: Bus, topology: Topology, settings: Settings, repos: Repos, hub: Hub) -> None:
        self.db = db
        self.bus = bus
        self.topology = topology
        self.settings = settings
        self.repos = repos
        self.hub = hub

    async def publish_decision(self, incident_id: UUID, decision: Decision, body: DecisionBody) -> dict[str, Any]:
        async with self.db.connection() as conn:
            incident = await self.repos.incidents.get(conn, incident_id)
            proposal = await self.repos.proposals.for_incident(conn, incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        if proposal is None:
            raise HTTPException(status_code=409, detail="incident has no proposal to decide")
        if incident.state is not State.proposed:
            raise HTTPException(status_code=409, detail=f"incident is {incident.state}, not proposed")
        message = SafetyDecision(
            source_agent=AGENT,
            at=utcnow(),
            incident_id=incident_id,
            decision=decision,
            reason=body.reason or f"{decision} by {body.by}",
            blast_radius=float(proposal.get("blast_radius") or 0.0),
            impacted=[str(x) for x in (proposal.get("impacted") or [])],
            decided_by=f"human:{body.by}",
        )
        await self.bus.publish(Subjects.INCIDENT_DECISION, message)
        log.info("human_decision", incident_id=str(incident_id), decision=str(decision), by=body.by)
        return {"incident_id": str(incident_id), "decision": str(decision), "msg_id": str(message.msg_id)}


def static_dir() -> Path:
    return Path(str(resources.files("argus.dashboard") / "static"))


def _system_router(ctx: Context) -> APIRouter:
    router = APIRouter()

    @router.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/readyz")
    async def readyz() -> dict[str, Any]:
        db_ok = await ctx.db.ping()
        nats_ok = ctx.bus.connected
        if not (db_ok and nats_ok):
            raise HTTPException(status_code=503, detail={"db": db_ok, "nats": nats_ok})
        return {"db": db_ok, "nats": nats_ok}

    @router.get("/metrics")
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @router.get("/api/health")
    async def api_health() -> dict[str, Any]:
        db_ok = await ctx.db.ping()
        agents = await ctx.db.heartbeats() if db_ok else []
        nats_ok = ctx.bus.connected
        return {
            "status": "ok" if db_ok and nats_ok else "degraded",
            "nats": nats_ok,
            "db": db_ok,
            "agents": [
                {"agent": a["agent"], "healthy": bool(a["healthy"]), "last_seen": a["last_seen"].isoformat()}
                for a in agents
            ],
            "llm_provider": ctx.settings.resolved_llm_provider,
            "settings": {
                "SAFETY_MAX_ACTIONS_PER_HOUR": ctx.settings.safety_max_actions_per_hour,
                "SAFETY_COOLDOWN_SEC": ctx.settings.safety_cooldown_sec,
                "ARGUS_MEMORY_ENABLED": ctx.settings.argus_memory_enabled,
                "LLM_PROVIDER": ctx.settings.resolved_llm_provider,
                "OBSERVER_INTERVAL_SEC": ctx.settings.observer_interval_sec,
            },
        }

    @router.get("/api/topology")
    async def api_topology() -> dict[str, Any]:
        topology = ctx.topology
        return {
            "gateway": topology.gateway,
            "services": {
                name: {
                    "container": node.container,
                    "depends_on": node.depends_on,
                    "blast_radius": round(topology.blast_radius(name), 3),
                }
                for name, node in topology.services.items()
            },
            "edges": [{"from": a, "to": b} for a, b in topology.graph.edges],
            "banned": topology.banned,
        }

    @router.get("/api/stats")
    async def stats() -> dict[str, Any]:
        async with ctx.db.connection() as conn:
            return _jsonable_dict(await ctx.repos.stats.summary(conn))

    return router


def _incident_router(ctx: Context) -> APIRouter:
    router = APIRouter(prefix="/api")
    repos = ctx.repos

    @router.get("/incidents")
    async def list_incidents(state: State | None = None, limit: int = 100) -> list[dict[str, Any]]:
        async with ctx.db.connection() as conn:
            rows = await repos.incidents.list(conn, state=state, limit=max(1, min(limit, 500)))
        return [r.model_dump(mode="json") for r in rows]

    @router.get("/incidents/{incident_id}")
    async def get_incident(incident_id: UUID) -> dict[str, Any]:
        async with ctx.db.connection() as conn:
            incident = await repos.incidents.get(conn, incident_id)
            if incident is None:
                raise HTTPException(status_code=404, detail="incident not found")
            payload = {
                "incident": incident.model_dump(mode="json"),
                "events": [e.model_dump(mode="json") for e in await repos.incidents.events(conn, incident_id)],
                "anomalies": await repos.anomalies.for_incident(conn, incident_id),
                "diagnoses": await repos.diagnoses.for_incident(conn, incident_id),
                "proposal": await repos.proposals.for_incident(conn, incident_id),
                "executions": await repos.executions.for_incident(conn, incident_id),
            }
        return _jsonable_dict(payload)

    @router.get("/proposals/pending")
    async def pending_proposals() -> list[dict[str, Any]]:
        async with ctx.db.connection() as conn:
            rows = await repos.proposals.pending(conn)
        return [_jsonable_dict(r) for r in rows]

    @router.post("/incidents/{incident_id}/approve", status_code=202)
    async def approve(incident_id: UUID, body: DecisionBody) -> dict[str, Any]:
        return await ctx.publish_decision(incident_id, Decision.approve, body)

    @router.post("/incidents/{incident_id}/reject", status_code=202)
    async def reject(incident_id: UUID, body: DecisionBody) -> dict[str, Any]:
        return await ctx.publish_decision(incident_id, Decision.deny, body)

    @router.get("/postmortems/{incident_id}")
    async def postmortem(incident_id: UUID) -> PlainTextResponse:
        path = ctx.settings.postmortem_dir / f"{incident_id}.md"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="postmortem not found")
        return PlainTextResponse(path.read_text(encoding="utf-8"), media_type="text/markdown")

    return router


def create_app(
    db: Db,
    bus: Bus,
    topology: Topology,
    settings: Settings,
    *,
    repos: Repos | None = None,
    hub: Hub | None = None,
) -> FastAPI:
    app = FastAPI(title="ARGUS dashboard", version="0.1.0", docs_url="/api/docs", openapi_url="/api/openapi.json")
    ctx = Context(db, bus, topology, settings, repos or Repos(db), hub or Hub())
    app.state.hub = ctx.hub
    static = static_dir()
    app.include_router(_system_router(ctx))
    app.include_router(_incident_router(ctx))

    @app.websocket("/ws")
    async def websocket(socket: WebSocket) -> None:
        await ctx.hub.serve(socket)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(static / "index.html")

    app.mount("/static", StaticFiles(directory=str(static)), name="static")
    return app


def _jsonable_dict(value: dict[str, Any]) -> dict[str, Any]:
    return {str(k): _jsonable(v) for k, v in value.items()}


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return _jsonable_dict(value)
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, UUID):
        return str(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value
