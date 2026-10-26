from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from argus.shared.models import CauseClass, IncidentClosed, IncidentEventRecord, Outcome, Severity, State
from argus.shared.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
OPENED = datetime(2026, 10, 27, 10, 0, tzinfo=UTC)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        topology_path=ROOT / "infra" / "topology.yaml",
        llm_provider="heuristic",
        embeddings_provider="fake",
        chroma_path=tmp_path / "chroma",
        postmortem_dir=tmp_path / "postmortems",
    )


def make_closed(**overrides) -> IncidentClosed:
    base = {
        "source_agent": "orchestrator",
        "incident_id": uuid4(),
        "service": "orders",
        "root_service": "orders",
        "outcome": Outcome.resolved,
        "severity": Severity.sev2,
        "cause_class": CauseClass.memory_leak,
        "runbook_id": "clear_fault",
        "opened_at": OPENED,
        "closed_at": OPENED + timedelta(seconds=42),
        "durations_sec": {"detected": 1.0, "diagnosing": 3.5, "remediating": 12.0},
        "fast_path": False,
        "mode": "heuristic",
        "confidence": 0.9,
    }
    base.update(overrides)
    return IncidentClosed(**base)


@pytest.fixture
def closed() -> IncidentClosed:
    return make_closed()


@pytest.fixture
def events(closed: IncidentClosed) -> list[IncidentEventRecord]:
    seq = [
        None,
        State.detected,
        State.triaged,
        State.diagnosing,
        State.proposed,
        State.remediating,
        State.verifying,
        State.closed,
    ]
    out = []
    for i in range(1, len(seq)):
        out.append(
            IncidentEventRecord(
                id=i,
                incident_id=closed.incident_id,
                from_state=seq[i - 1],
                to_state=seq[i],
                by_agent="orchestrator",
                at=OPENED + timedelta(seconds=i * 5),
                payload={"reason": f"step {i}"},
            )
        )
    return out
