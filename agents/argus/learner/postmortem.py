from importlib import resources
from pathlib import Path
from typing import Any

from jinja2 import Environment, StrictUndefined, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from argus.shared.models import IncidentClosed, IncidentEventRecord


class PostmortemInputs(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    closed: IncidentClosed
    events: list[IncidentEventRecord] = Field(default_factory=list)
    anomalies: list[dict[str, Any]] = Field(default_factory=list)
    diagnoses: list[dict[str, Any]] = Field(default_factory=list)
    executions: list[dict[str, Any]] = Field(default_factory=list)


def _environment() -> Environment:
    return Environment(
        undefined=StrictUndefined,
        autoescape=select_autoescape(enabled_extensions=(), default_for_string=False, default=False),
    )


_TEMPLATE_TEXT = (resources.files("argus.learner") / "templates" / "postmortem.md.j2").read_text(encoding="utf-8")
_TEMPLATE = _environment().from_string(_TEMPLATE_TEXT)


def summarize(inputs: PostmortemInputs) -> str:
    closed = inputs.closed
    signals = sorted({_signal_key(a) for a in inputs.anomalies})
    parts = [
        f"Incident on {closed.service}",
        f"root cause class {closed.cause_class or 'undiagnosed'}",
        f"signals {', '.join(signals) if signals else 'none recorded'}",
        f"runbook {closed.runbook_id or 'none'}",
        f"outcome {closed.outcome}",
        f"severity {closed.severity or 'unassigned'}",
    ]
    if closed.fast_path:
        parts.append("resolved through the memory fast path")
    return "; ".join(parts) + "."


def _signal_key(anomaly: dict[str, Any]) -> str:
    dependency = anomaly.get("dependency")
    signal = str(anomaly.get("signal"))
    return f"{signal}:{dependency}" if dependency else signal


def render(inputs: PostmortemInputs) -> str:
    closed = inputs.closed
    total = (closed.closed_at - closed.opened_at).total_seconds()
    return _TEMPLATE.render(
        closed=closed,
        events=inputs.events,
        anomalies=inputs.anomalies,
        diagnoses=inputs.diagnoses,
        executions=inputs.executions,
        total_seconds=total,
        summary=summarize(inputs),
    )


def write(inputs: PostmortemInputs, directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{inputs.closed.incident_id}.md"
    path.write_text(render(inputs), encoding="utf-8")
    return path
