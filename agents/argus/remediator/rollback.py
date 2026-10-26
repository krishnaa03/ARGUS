from typing import Any

from argus.shared.logging import get_logger

from .runbooks import Runbook

log = get_logger(__name__)


async def rollback(runbook: Runbook, target: str, reason: str) -> dict[str, Any]:
    log.warning("rollback_requested", runbook=runbook.id, target=target, reason=reason, kind=runbook.rollback.type)
    return {"rolled_back": False, "rollback_type": runbook.rollback.type, "reason": reason}
