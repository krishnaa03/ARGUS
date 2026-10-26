from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from argus.shared.db import Db, RunbookStatsRepo
from argus.shared.models import utcnow


class StatsRepo:
    def __init__(self, db: Db) -> None:
        self.db = db
        self.runbooks = RunbookStatsRepo(db)

    async def summary(self, conn: AsyncConnection, *, since: datetime | None = None) -> dict[str, Any]:
        since = since or (utcnow() - timedelta(hours=24))
        by_state = await conn.execute(text("SELECT state, COUNT(*) FROM incidents GROUP BY state"))
        by_outcome = await conn.execute(
            text("SELECT outcome, COUNT(*) FROM incidents WHERE outcome IS NOT NULL GROUP BY outcome")
        )
        timing = await conn.execute(
            text(
                "SELECT AVG(EXTRACT(EPOCH FROM (i.detected_at - a.first))) AS mttd, "
                "AVG(EXTRACT(EPOCH FROM (i.verified_at - i.detected_at))) AS mttr, COUNT(*) AS n "
                "FROM incidents i LEFT JOIN ("
                "SELECT incident_id, MIN(first_breach_at) AS first FROM anomalies GROUP BY incident_id"
                ") a ON a.incident_id = i.id WHERE i.opened_at >= :since"
            ),
            {"since": since},
        )
        row = timing.first()
        return {
            "since": since.isoformat(),
            "by_state": {str(r[0]): int(r[1]) for r in by_state.all()},
            "by_outcome": {str(r[0]): int(r[1]) for r in by_outcome.all()},
            "mttd_sec": float(row[0]) if row and row[0] is not None else None,
            "mttr_sec": float(row[1]) if row and row[1] is not None else None,
            "incidents": int(row[2]) if row else 0,
            "runbooks": await self.runbooks.all(conn),
        }
