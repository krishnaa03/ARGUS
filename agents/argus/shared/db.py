import asyncio
import json
import sys
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from importlib import resources
from itertools import pairwise
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from argus.shared.logging import get_logger
from argus.shared.models import (
    CauseClass,
    Decision,
    Diagnosis,
    ExecutionStatus,
    IncidentEventRecord,
    IncidentRecord,
    Outcome,
    Severity,
    State,
    utcnow,
)
from argus.shared.settings import Settings, get_settings

log = get_logger(__name__)
MIGRATION_LOCK_KEY = 7_420_201


def _json(value: Any) -> str:
    return json.dumps(value, default=str, separators=(",", ":"))


def _row_dict(row: Row[Any]) -> dict[str, Any]:
    data = dict(row._mapping)
    for key, value in data.items():
        if isinstance(value, str) and key in {
            "payload",
            "detail",
            "hypotheses",
            "scores",
            "memory_hits",
            "impacted",
        }:
            data[key] = json.loads(value)
    return data


class Db:
    def __init__(self, url: str, *, pool_size: int = 5) -> None:
        self._engine: AsyncEngine = create_async_engine(url, pool_size=pool_size, max_overflow=5, pool_pre_ping=True)

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "Db":
        return cls((settings or get_settings()).database_url)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    async def close(self) -> None:
        await self._engine.dispose()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AsyncConnection]:
        async with self._engine.begin() as conn:
            yield conn

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[AsyncConnection]:
        async with self._engine.connect() as conn:
            yield conn

    async def ping(self) -> bool:
        try:
            async with self._engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception:
            log.warning("db_ping_failed", exc_info=True)
            return False
        return True

    async def migrate(self) -> list[str]:
        applied: list[str] = []
        async with self._engine.begin() as conn:
            await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
            await conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS schema_migrations "
                    "(name TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT now())"
                )
            )
            done = {r[0] for r in (await conn.execute(text("SELECT name FROM schema_migrations"))).all()}
            for name, sql in _load_migrations():
                if name in done:
                    continue
                for statement in _split_statements(sql):
                    await conn.execute(text(statement))
                await conn.execute(text("INSERT INTO schema_migrations (name) VALUES (:name)"), {"name": name})
                applied.append(name)
        if applied:
            log.info("migrations_applied", names=applied)
        return applied

    async def claim_message(self, conn: AsyncConnection, msg_id: UUID, agent: str) -> bool:
        result = await conn.execute(
            text("INSERT INTO processed_messages (msg_id, agent) VALUES (:msg_id, :agent) ON CONFLICT DO NOTHING"),
            {"msg_id": msg_id, "agent": agent},
        )
        return (result.rowcount or 0) == 1

    async def upsert_heartbeat(self, agent: str, healthy: bool, at: datetime) -> None:
        async with self.transaction() as conn:
            await conn.execute(
                text(
                    "INSERT INTO agent_heartbeats (agent, healthy, last_seen) VALUES (:agent, :healthy, :at) "
                    "ON CONFLICT (agent) DO UPDATE SET healthy = EXCLUDED.healthy, last_seen = EXCLUDED.last_seen"
                ),
                {"agent": agent, "healthy": healthy, "at": at},
            )

    async def heartbeats(self) -> list[dict[str, Any]]:
        async with self.connection() as conn:
            rows = await conn.execute(text("SELECT agent, healthy, last_seen FROM agent_heartbeats ORDER BY agent"))
            return [_row_dict(r) for r in rows.all()]


def _load_migrations() -> list[tuple[str, str]]:
    folder = resources.files("argus.shared") / "migrations"
    items = sorted((p for p in folder.iterdir() if p.name.endswith(".sql")), key=lambda p: p.name)
    return [(p.name, p.read_text(encoding="utf-8")) for p in items]


def _split_statements(sql: str) -> list[str]:
    return [s.strip() for s in sql.split(";") if s.strip()]


class IncidentRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def open_incident_for(self, conn: AsyncConnection, service: str) -> IncidentRecord | None:
        row = (
            await conn.execute(
                text(
                    "SELECT * FROM incidents WHERE service = :service AND state <> 'closed' "
                    "ORDER BY opened_at DESC LIMIT 1"
                ),
                {"service": service},
            )
        ).first()
        return IncidentRecord.model_validate(_row_dict(row)) if row else None

    async def open_incidents(self, conn: AsyncConnection) -> list[IncidentRecord]:
        rows = await conn.execute(text("SELECT * FROM incidents WHERE state <> 'closed' ORDER BY opened_at"))
        return [IncidentRecord.model_validate(_row_dict(r)) for r in rows.all()]

    async def recently_closed_for(self, conn: AsyncConnection, service: str, since: datetime) -> IncidentRecord | None:
        row = (
            await conn.execute(
                text(
                    "SELECT * FROM incidents WHERE service = :service AND state = 'closed' "
                    "AND closed_at >= :since ORDER BY closed_at DESC LIMIT 1"
                ),
                {"service": service, "since": since},
            )
        ).first()
        return IncidentRecord.model_validate(_row_dict(row)) if row else None

    async def get(self, conn: AsyncConnection, incident_id: UUID, *, for_update: bool = False) -> IncidentRecord | None:
        suffix = " FOR UPDATE" if for_update else ""
        row = (await conn.execute(text(f"SELECT * FROM incidents WHERE id = :id{suffix}"), {"id": incident_id})).first()
        return IncidentRecord.model_validate(_row_dict(row)) if row else None

    async def create(
        self,
        conn: AsyncConnection,
        *,
        service: str,
        root_service: str,
        opened_at: datetime,
        deadline_at: datetime,
        incident_id: UUID | None = None,
    ) -> IncidentRecord:
        incident_id = incident_id or uuid4()
        await conn.execute(
            text(
                "INSERT INTO incidents (id, service, root_service, state, opened_at, updated_at, deadline_at, "
                "detected_at) "
                "VALUES (:id, :service, :root, 'detected', :opened, :opened, :deadline, :opened)"
            ),
            {
                "id": incident_id,
                "service": service,
                "root": root_service,
                "opened": opened_at,
                "deadline": deadline_at,
            },
        )
        await self.add_event(conn, incident_id, None, State.detected, "orchestrator", opened_at, {})
        record = await self.get(conn, incident_id)
        if record is None:
            msg = "incident vanished after insert"
            raise RuntimeError(msg)
        return record

    async def transition(
        self,
        conn: AsyncConnection,
        incident_id: UUID,
        *,
        from_state: State,
        to_state: State,
        by_agent: str,
        at: datetime,
        deadline_at: datetime | None,
        outcome: Outcome | None = None,
        severity: Severity | None = None,
        payload: dict[str, Any] | None = None,
        fields: dict[str, Any] | None = None,
    ) -> int:
        sets = ["state = :to_state", "updated_at = :at", "deadline_at = :deadline"]
        params: dict[str, Any] = {
            "id": incident_id,
            "from_state": from_state,
            "to_state": to_state,
            "at": at,
            "deadline": deadline_at,
        }
        if outcome is not None:
            sets.append("outcome = :outcome")
            sets.append("closed_at = :at")
            params["outcome"] = outcome
        if severity is not None:
            sets.append("severity = :severity")
            params["severity"] = severity
        for key, value in (fields or {}).items():
            sets.append(f"{key} = :f_{key}")
            params[f"f_{key}"] = value
        result = await conn.execute(
            text(f"UPDATE incidents SET {', '.join(sets)} WHERE id = :id AND state = :from_state"),
            params,
        )
        count = result.rowcount or 0
        if count:
            await self.add_event(conn, incident_id, from_state, to_state, by_agent, at, payload or {})
        return count

    async def add_event(
        self,
        conn: AsyncConnection,
        incident_id: UUID,
        from_state: State | None,
        to_state: State,
        by_agent: str,
        at: datetime,
        payload: dict[str, Any],
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO incident_events (incident_id, from_state, to_state, by_agent, at, payload) "
                "VALUES (:incident_id, :from_state, :to_state, :by_agent, :at, CAST(:payload AS jsonb))"
            ),
            {
                "incident_id": incident_id,
                "from_state": from_state,
                "to_state": to_state,
                "by_agent": by_agent,
                "at": at,
                "payload": _json(payload),
            },
        )

    async def set_fields(self, conn: AsyncConnection, incident_id: UUID, **fields: Any) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = :{k}" for k in fields)
        await conn.execute(
            text(f"UPDATE incidents SET {sets}, updated_at = now() WHERE id = :id"),
            {"id": incident_id, **fields},
        )

    async def past_deadline(self, conn: AsyncConnection, now: datetime) -> list[IncidentRecord]:
        rows = await conn.execute(
            text(
                "SELECT * FROM incidents WHERE state <> 'closed' AND deadline_at IS NOT NULL "
                "AND deadline_at <= :now ORDER BY deadline_at FOR UPDATE SKIP LOCKED"
            ),
            {"now": now},
        )
        return [IncidentRecord.model_validate(_row_dict(r)) for r in rows.all()]

    async def events(self, conn: AsyncConnection, incident_id: UUID) -> list[IncidentEventRecord]:
        rows = await conn.execute(
            text("SELECT * FROM incident_events WHERE incident_id = :id ORDER BY id"),
            {"id": incident_id},
        )
        return [IncidentEventRecord.model_validate(_row_dict(r)) for r in rows.all()]

    async def list(
        self,
        conn: AsyncConnection,
        *,
        state: State | None = None,
        limit: int = 100,
        since: datetime | None = None,
    ) -> list[IncidentRecord]:
        clauses = []
        params: dict[str, Any] = {"limit": limit}
        if state is not None:
            clauses.append("state = :state")
            params["state"] = state
        if since is not None:
            clauses.append("opened_at >= :since")
            params["since"] = since
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await conn.execute(
            text(f"SELECT * FROM incidents{where} ORDER BY opened_at DESC LIMIT :limit"),
            params,
        )
        return [IncidentRecord.model_validate(_row_dict(r)) for r in rows.all()]

    async def durations(self, conn: AsyncConnection, incident_id: UUID) -> dict[str, float]:
        events = await self.events(conn, incident_id)
        totals: dict[str, float] = {}
        for prev, nxt in pairwise(events):
            totals[prev.to_state] = totals.get(prev.to_state, 0.0) + (nxt.at - prev.at).total_seconds()
        return totals


class AnomalyRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def insert(
        self,
        conn: AsyncConnection,
        *,
        anomaly_id: UUID,
        incident_id: UUID | None,
        service: str,
        signal: str,
        dependency: str | None,
        value: float,
        baseline: float,
        zscore: float,
        monotonic: bool,
        first_breach_at: datetime,
        detected_at: datetime,
        detail: dict[str, Any],
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO anomalies (id, incident_id, service, signal, dependency, value, baseline, zscore, "
                "monotonic, first_breach_at, detected_at, detail) VALUES (:id, :incident_id, :service, :signal, "
                ":dependency, :value, :baseline, :zscore, :monotonic, :first_breach_at, :detected_at, "
                "CAST(:detail AS jsonb)) ON CONFLICT (id) DO NOTHING"
            ),
            {
                "id": anomaly_id,
                "incident_id": incident_id,
                "service": service,
                "signal": signal,
                "dependency": dependency,
                "value": value,
                "baseline": baseline,
                "zscore": zscore,
                "monotonic": monotonic,
                "first_breach_at": first_breach_at,
                "detected_at": detected_at,
                "detail": _json(detail),
            },
        )

    async def for_incident(self, conn: AsyncConnection, incident_id: UUID) -> list[dict[str, Any]]:
        rows = await conn.execute(
            text("SELECT * FROM anomalies WHERE incident_id = :id ORDER BY detected_at"),
            {"id": incident_id},
        )
        return [_row_dict(r) for r in rows.all()]

    async def for_service_since(self, conn: AsyncConnection, service: str, since: datetime) -> list[dict[str, Any]]:
        rows = await conn.execute(
            text("SELECT * FROM anomalies WHERE service = :service AND detected_at >= :since ORDER BY detected_at"),
            {"service": service, "since": since},
        )
        return [_row_dict(r) for r in rows.all()]

    async def recent_services(self, conn: AsyncConnection, since: datetime) -> dict[str, datetime]:
        rows = await conn.execute(
            text(
                "SELECT service, MIN(first_breach_at) AS first FROM anomalies WHERE detected_at >= :since "
                "GROUP BY service"
            ),
            {"since": since},
        )
        return {r[0]: r[1] for r in rows.all()}


class DiagnosisRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def insert(self, conn: AsyncConnection, diagnosis: Diagnosis) -> None:
        await conn.execute(
            text(
                "INSERT INTO diagnoses (id, incident_id, mode, hypotheses, scores, winner, confidence, false_positive, "
                "cause_class, cause_service, runbook_id, duration_ms, memory_hits, created_at) "
                "VALUES (:id, :incident_id, "
                ":mode, CAST(:hypotheses AS jsonb), CAST(:scores AS jsonb), :winner, :confidence, :false_positive, "
                ":cause_class, :cause_service, :runbook_id, :duration_ms, CAST(:memory_hits AS jsonb), :created_at) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {
                "id": diagnosis.msg_id,
                "incident_id": diagnosis.incident_id,
                "mode": diagnosis.mode,
                "hypotheses": _json([h.model_dump(mode="json") for h in diagnosis.hypotheses]),
                "scores": _json([{**s.model_dump(), "total": s.total} for s in diagnosis.scores]),
                "winner": diagnosis.winner,
                "confidence": diagnosis.confidence,
                "false_positive": diagnosis.false_positive,
                "cause_class": diagnosis.cause_class,
                "cause_service": diagnosis.cause_service,
                "runbook_id": diagnosis.runbook_id,
                "duration_ms": diagnosis.duration_ms,
                "memory_hits": _json([h.model_dump(mode="json") for h in diagnosis.memory_hits]),
                "created_at": diagnosis.at,
            },
        )

    async def for_incident(self, conn: AsyncConnection, incident_id: UUID) -> list[dict[str, Any]]:
        rows = await conn.execute(
            text("SELECT * FROM diagnoses WHERE incident_id = :id ORDER BY created_at"),
            {"id": incident_id},
        )
        return [_row_dict(r) for r in rows.all()]


class ProposalRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def insert(
        self,
        conn: AsyncConnection,
        *,
        proposal_id: UUID,
        incident_id: UUID,
        diagnosis_id: UUID | None,
        target: str,
        cause_class: CauseClass,
        runbook_id: str,
        confidence: float,
        created_at: datetime,
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO proposals (id, incident_id, diagnosis_id, target, cause_class, runbook_id, confidence, "
                "created_at) "
                "VALUES (:id, :incident_id, :diagnosis_id, :target, :cause_class, :runbook_id, :confidence, "
                ":created_at) "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {
                "id": proposal_id,
                "incident_id": incident_id,
                "diagnosis_id": diagnosis_id,
                "target": target,
                "cause_class": cause_class,
                "runbook_id": runbook_id,
                "confidence": confidence,
                "created_at": created_at,
            },
        )

    async def decide(
        self,
        conn: AsyncConnection,
        *,
        incident_id: UUID,
        decision: Decision,
        reason: str,
        decided_by: str,
        blast_radius: float | None,
        impacted: Sequence[str],
        decided_at: datetime,
    ) -> None:
        await conn.execute(
            text(
                "UPDATE proposals SET decision = :decision, reason = :reason, decided_by = :decided_by, "
                "blast_radius = COALESCE(:blast_radius, blast_radius), impacted = CAST(:impacted AS jsonb), "
                "decided_at = :decided_at WHERE incident_id = :incident_id"
            ),
            {
                "incident_id": incident_id,
                "decision": decision,
                "reason": reason,
                "decided_by": decided_by,
                "blast_radius": blast_radius,
                "impacted": _json(list(impacted)),
                "decided_at": decided_at,
            },
        )

    async def for_incident(self, conn: AsyncConnection, incident_id: UUID) -> dict[str, Any] | None:
        row = (
            await conn.execute(
                text("SELECT * FROM proposals WHERE incident_id = :id ORDER BY created_at DESC LIMIT 1"),
                {"id": incident_id},
            )
        ).first()
        return _row_dict(row) if row else None

    async def pending(self, conn: AsyncConnection) -> list[dict[str, Any]]:
        rows = await conn.execute(
            text(
                "SELECT p.*, i.state, i.service AS incident_service, i.severity FROM proposals p "
                "JOIN incidents i ON i.id = p.incident_id WHERE p.decision = 'needs_human' AND i.state = 'proposed' "
                "ORDER BY p.created_at"
            )
        )
        return [_row_dict(r) for r in rows.all()]


class ExecutionRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def upsert(
        self,
        conn: AsyncConnection,
        *,
        execution_id: UUID,
        incident_id: UUID,
        runbook_id: str,
        target: str,
        status: ExecutionStatus,
        detail: dict[str, Any],
        started_at: datetime,
        finished_at: datetime | None,
    ) -> None:
        await conn.execute(
            text(
                "INSERT INTO executions (id, incident_id, runbook_id, target, status, detail, started_at, finished_at) "
                "VALUES (:id, :incident_id, :runbook_id, :target, :status, CAST(:detail AS jsonb), :started_at, "
                ":finished_at) "
                "ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, detail = EXCLUDED.detail, "
                "finished_at = EXCLUDED.finished_at"
            ),
            {
                "id": execution_id,
                "incident_id": incident_id,
                "runbook_id": runbook_id,
                "target": target,
                "status": status,
                "detail": _json(detail),
                "started_at": started_at,
                "finished_at": finished_at,
            },
        )

    async def for_incident(self, conn: AsyncConnection, incident_id: UUID) -> list[dict[str, Any]]:
        rows = await conn.execute(
            text("SELECT * FROM executions WHERE incident_id = :id ORDER BY started_at"),
            {"id": incident_id},
        )
        return [_row_dict(r) for r in rows.all()]

    async def actions_on_target_since(self, conn: AsyncConnection, target: str, since: datetime) -> int:
        row = (
            await conn.execute(
                text(
                    "SELECT COUNT(*) FROM executions WHERE target = :target AND started_at >= :since "
                    "AND runbook_id <> 'scale_noop'"
                ),
                {"target": target, "since": since},
            )
        ).first()
        return int(row[0]) if row else 0

    async def last_action_on_target(self, conn: AsyncConnection, target: str) -> datetime | None:
        row = (
            await conn.execute(
                text("SELECT MAX(started_at) FROM executions WHERE target = :target AND runbook_id <> 'scale_noop'"),
                {"target": target},
            )
        ).first()
        return row[0] if row else None


class RunbookStatsRepo:
    def __init__(self, db: Db) -> None:
        self.db = db

    async def record(self, conn: AsyncConnection, runbook_id: str, service: str, *, success: bool) -> None:
        await conn.execute(
            text(
                "INSERT INTO runbook_stats (runbook_id, service, successes, failures, updated_at) "
                "VALUES (:runbook_id, :service, :s, :f, now()) ON CONFLICT (runbook_id, service) DO UPDATE SET "
                "successes = runbook_stats.successes + EXCLUDED.successes, "
                "failures = runbook_stats.failures + EXCLUDED.failures, updated_at = now()"
            ),
            {
                "runbook_id": runbook_id,
                "service": service,
                "s": int(success),
                "f": int(not success),
            },
        )

    async def get(self, conn: AsyncConnection, runbook_id: str, service: str) -> tuple[int, int]:
        row = (
            await conn.execute(
                text("SELECT successes, failures FROM runbook_stats WHERE runbook_id = :r AND service = :s"),
                {"r": runbook_id, "s": service},
            )
        ).first()
        return (int(row[0]), int(row[1])) if row else (0, 0)

    async def all(self, conn: AsyncConnection) -> list[dict[str, Any]]:
        rows = await conn.execute(text("SELECT * FROM runbook_stats ORDER BY runbook_id, service"))
        return [_row_dict(r) for r in rows.all()]


def deadline_after(now: datetime, seconds: float | None) -> datetime | None:
    return now + timedelta(seconds=seconds) if seconds is not None else None


async def _migrate_main() -> int:
    db = Db.from_settings()
    try:
        applied = await db.migrate()
    finally:
        await db.close()
    sys.stdout.write(f"applied {len(applied)} migration(s)\n")
    return 0


def run_migrations_cli() -> None:
    raise SystemExit(asyncio.run(_migrate_main()))


__all__ = [
    "AnomalyRepo",
    "Db",
    "DiagnosisRepo",
    "ExecutionRepo",
    "IncidentRepo",
    "ProposalRepo",
    "RunbookStatsRepo",
    "deadline_after",
    "utcnow",
]
