from enum import StrEnum
from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from argus.shared.models import CauseClass


class ActionType(StrEnum):
    docker_restart = "docker_restart"
    admin_clear_fault = "admin_clear_fault"
    toxiproxy_reset = "toxiproxy_reset"
    noop = "noop"


class ActionSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: ActionType
    proxy: str | None = None


class VerifySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    probes: int = Field(ge=1, le=10)
    interval_sec: float = Field(ge=0, le=60)
    require_error_rate_below: float = Field(ge=0, le=1)


class RollbackSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["none"]


class Runbook(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1, pattern=r"^[a-z][a-z0-9_]*$")
    applies_to: list[CauseClass] = Field(min_length=1)
    action: ActionSpec
    verify: VerifySpec
    rollback: RollbackSpec


class RunbookError(Exception):
    pass


class RunbookLibrary:
    def __init__(self, runbooks: list[Runbook]) -> None:
        by_id: dict[str, Runbook] = {}
        by_cause: dict[CauseClass, Runbook] = {}
        for runbook in runbooks:
            if runbook.id in by_id:
                raise RunbookError(f"duplicate runbook id {runbook.id}")
            by_id[runbook.id] = runbook
            for cause in runbook.applies_to:
                if cause in by_cause:
                    raise RunbookError(f"cause {cause} is claimed by both {by_cause[cause].id} and {runbook.id}")
                by_cause[cause] = runbook
        missing = [c for c in CauseClass if c not in by_cause]
        if missing:
            raise RunbookError(f"no runbook covers cause classes {[str(c) for c in missing]}")
        self._by_id = by_id
        self._by_cause = by_cause

    @classmethod
    def load(cls, directory: Path | None = None) -> "RunbookLibrary":
        folder = directory if directory is not None else Path(str(resources.files("argus.remediator") / "runbooks"))
        files = sorted(folder.glob("*.yaml"))
        if not files:
            raise RunbookError(f"no runbooks found in {folder}")
        runbooks: list[Runbook] = []
        for file in files:
            try:
                raw = yaml.safe_load(file.read_text(encoding="utf-8"))
                runbooks.append(Runbook.model_validate(raw))
            except (yaml.YAMLError, ValidationError) as exc:
                raise RunbookError(f"invalid runbook {file.name}: {exc}") from exc
        return cls(runbooks)

    @property
    def ids(self) -> list[str]:
        return sorted(self._by_id)

    def get(self, runbook_id: str) -> Runbook:
        try:
            return self._by_id[runbook_id]
        except KeyError as exc:
            raise RunbookError(f"unknown runbook {runbook_id}") from exc

    def for_cause(self, cause: CauseClass) -> Runbook:
        return self._by_cause[cause]
