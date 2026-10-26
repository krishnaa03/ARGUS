from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field

SCHEMA_VERSION = 1


def utcnow() -> datetime:
    return datetime.now(tz=UTC)


class State(StrEnum):
    detected = "detected"
    triaged = "triaged"
    diagnosing = "diagnosing"
    proposed = "proposed"
    remediating = "remediating"
    verifying = "verifying"
    closed = "closed"


class Outcome(StrEnum):
    resolved = "resolved"
    escalated = "escalated"
    false_positive = "false_positive"
    rolled_back = "rolled_back"


class Severity(StrEnum):
    sev1 = "sev1"
    sev2 = "sev2"
    sev3 = "sev3"


class CauseClass(StrEnum):
    container_kill = "container_kill"
    cpu_spike = "cpu_spike"
    memory_leak = "memory_leak"
    error_burst = "error_burst"
    latency_injection = "latency_injection"
    dependency_outage = "dependency_outage"
    none = "none"


class Signal(StrEnum):
    health = "health"
    container_down = "container_down"
    error_rate = "error_rate"
    latency_p95 = "latency_p95"
    cpu_rate = "cpu_rate"
    rss = "rss"
    log_errors = "log_errors"
    synthetic = "synthetic"
    dependency_latency = "dependency_latency"
    dependency_errors = "dependency_errors"


class Decision(StrEnum):
    approve = "approve"
    deny = "deny"
    needs_human = "needs_human"


class ExecutionStatus(StrEnum):
    started = "started"
    done = "done"
    verified = "verified"
    failed = "failed"
    rolled_back = "rolled_back"


DiagnosisMode = Literal["llm", "heuristic", "fast_path"]
HypothesisRole = Literal["primary", "advocate", "devil"]


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=False)

    msg_id: UUID = Field(default_factory=uuid4)
    schema_version: int = SCHEMA_VERSION
    at: datetime = Field(default_factory=utcnow)
    source_agent: str


class Anomaly(Message):
    service: str
    signal: Signal
    value: float
    baseline: float
    zscore: float
    first_breach_at: datetime
    detected_at: datetime
    dependency: str | None = None
    monotonic: bool = False
    detail: dict[str, Any] = Field(default_factory=dict)

    @property
    def signal_key(self) -> str:
        return f"{self.signal}:{self.dependency}" if self.dependency else str(self.signal)


class IncidentOpened(Message):
    incident_id: UUID
    service: str
    root_service: str
    anomaly_ids: list[UUID]
    opened_at: datetime


class EvidenceRequest(Message):
    incident_id: UUID
    service: str
    window_start: datetime
    window_end: datetime


class Transition(Message):
    incident_id: UUID
    service: str
    from_state: State | None
    to_state: State
    by_agent: str
    severity: Severity | None = None
    outcome: Outcome | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class MemoryHit(BaseModel):
    incident_id: UUID
    similarity: float
    service: str
    cause_class: CauseClass
    runbook_id: str
    outcome: Outcome
    severity: Severity
    opened_at: datetime
    postmortem_path: str


class MemoryQuery(BaseModel):
    service: str
    text: str
    k: int = Field(default=3, ge=1, le=10)


class MemoryReply(BaseModel):
    hits: list[MemoryHit] = Field(default_factory=list)
    enabled: bool = True


class Hypothesis(BaseModel):
    role: HypothesisRole
    cause_class: CauseClass
    cause_service: str
    explained_signals: list[str] = Field(default_factory=list)
    first_cause_ts: datetime | None = None
    runbook_id: str
    rationale: str = ""


class HypothesisScore(BaseModel):
    evidence_coverage: float = Field(ge=0, le=40)
    temporal_order: float = Field(ge=0, le=30)
    graph_plausibility: float = Field(ge=0, le=30)

    @property
    def total(self) -> float:
        return self.evidence_coverage + self.temporal_order + self.graph_plausibility


class Diagnosis(Message):
    incident_id: UUID
    service: str
    hypotheses: list[Hypothesis]
    scores: list[HypothesisScore]
    winner: int
    confidence: float = Field(ge=0, le=1)
    mode: DiagnosisMode
    false_positive: bool = False
    cause_class: CauseClass
    cause_service: str
    runbook_id: str
    duration_ms: int = Field(ge=0)
    memory_hits: list[MemoryHit] = Field(default_factory=list)


class Proposal(Message):
    incident_id: UUID
    target: str
    cause_class: CauseClass
    runbook_id: str
    confidence: float = Field(ge=0, le=1)
    diagnosis_id: UUID


class SafetyDecision(Message):
    incident_id: UUID
    decision: Decision
    reason: str
    blast_radius: float = Field(ge=0, le=1)
    impacted: list[str] = Field(default_factory=list)
    decided_by: str


class Execution(Message):
    incident_id: UUID
    runbook_id: str
    target: str
    status: ExecutionStatus
    detail: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime
    finished_at: datetime | None = None


class IncidentClosed(Message):
    incident_id: UUID
    service: str
    root_service: str
    outcome: Outcome
    severity: Severity | None
    cause_class: CauseClass | None
    runbook_id: str | None
    opened_at: datetime
    closed_at: datetime
    durations_sec: dict[str, float] = Field(default_factory=dict)
    fast_path: bool = False
    mode: DiagnosisMode | None = None
    confidence: float | None = None


class Heartbeat(Message):
    agent: str
    healthy: bool = True


class IncidentRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    service: str
    root_service: str
    state: State
    severity: Severity | None
    outcome: Outcome | None
    opened_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    deadline_at: datetime | None
    cause_class: CauseClass | None
    runbook_id: str | None
    confidence: float | None
    needs_human: bool
    fast_path: bool
    diagnosis_mode: DiagnosisMode | None


class IncidentEventRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    incident_id: UUID
    from_state: State | None
    to_state: State
    by_agent: str
    at: datetime
    payload: dict[str, Any]
