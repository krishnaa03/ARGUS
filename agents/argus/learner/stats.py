from typing import Any

from sqlalchemy.ext.asyncio import AsyncConnection

from argus.shared.db import RunbookStatsRepo
from argus.shared.models import Outcome

STATS_OUTCOMES = frozenset({Outcome.resolved, Outcome.rolled_back, Outcome.escalated})


def counts_toward_stats(outcome: Outcome, runbook_id: str | None) -> bool:
    return bool(runbook_id) and outcome in STATS_OUTCOMES


def success_rate(successes: int, failures: int) -> float | None:
    total = successes + failures
    return successes / total if total else None


async def record_outcome(
    repo: RunbookStatsRepo, conn: AsyncConnection, runbook_id: str | None, service: str, outcome: Outcome
) -> bool:
    if runbook_id is None or not counts_toward_stats(outcome, runbook_id):
        return False
    await repo.record(conn, runbook_id, service, success=outcome is Outcome.resolved)
    return True


async def summary(repo: RunbookStatsRepo, conn: AsyncConnection) -> list[dict[str, Any]]:
    rows = await repo.all(conn)
    return [{**row, "success_rate": success_rate(int(row["successes"]), int(row["failures"]))} for row in rows]
