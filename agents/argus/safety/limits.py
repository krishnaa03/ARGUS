from datetime import datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncConnection

from argus.shared.db import ExecutionRepo
from argus.shared.models import Decision
from argus.shared.settings import Settings

from .policy import Verdict


async def check_limits(
    executions: ExecutionRepo,
    conn: AsyncConnection,
    *,
    target: str,
    now: datetime,
    settings: Settings,
) -> Verdict | None:
    recent = await executions.actions_on_target_since(conn, target, now - timedelta(hours=1))
    if recent >= settings.safety_max_actions_per_hour:
        return Verdict(
            Decision.needs_human,
            "rate_limit",
            f"{recent} actions on {target} in the last hour, limit {settings.safety_max_actions_per_hour}",
        )
    last = await executions.last_action_on_target(conn, target)
    if last is not None:
        elapsed = (now - last).total_seconds()
        if elapsed < settings.safety_cooldown_sec:
            return Verdict(
                Decision.needs_human,
                "cooldown",
                f"last action on {target} was {elapsed:.0f}s ago, cooldown {settings.safety_cooldown_sec}s",
            )
    return None
