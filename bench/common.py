from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path
from typing import Any

import httpx

FAULT_CLASSES = (
    "container_kill",
    "cpu_spike",
    "memory_leak",
    "error_burst",
    "latency_injection",
    "dependency_outage",
)
TARGET_SERVICES = ("api-gateway", "orders", "inventory", "payments")
FP_GRACE = timedelta(seconds=60)
CAMPAIGN_SAFETY_LIMITS = {"SAFETY_MAX_ACTIONS_PER_HOUR": 10000, "SAFETY_COOLDOWN_SEC": 0}


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def now_utc() -> datetime:
    return datetime.now(tz=UTC)


def iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


@dataclass
class Fault:
    fault_id: str
    run_id: str
    fault_class: str
    target: str
    injected_at: datetime
    cleared_at: datetime | None
    cleared_by: str | None = None
    params: dict[str, Any] = field(default_factory=dict)

    @property
    def window_end(self) -> datetime:
        cleared = self.cleared_at or (self.injected_at + timedelta(seconds=120))
        return cleared + FP_GRACE

    def covers(self, ts: datetime) -> bool:
        return self.injected_at <= ts <= self.window_end

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> Fault:
        injected = parse_ts(raw["injected_at"])
        if injected is None:
            msg = f"fault {raw.get('fault_id')} has no injected_at"
            raise ValueError(msg)
        return cls(
            fault_id=str(raw["fault_id"]),
            run_id=str(raw.get("run_id", "")),
            fault_class=str(raw["class"]),
            target=str(raw["target"]),
            injected_at=injected,
            cleared_at=parse_ts(raw.get("cleared_at")),
            cleared_by=raw.get("cleared_by"),
            params=dict(raw.get("params") or {}),
        )


@dataclass
class Incident:
    incident_id: str
    service: str
    state: str
    outcome: str | None
    opened_at: datetime
    detected_at: datetime | None
    verified_at: datetime | None
    closed_at: datetime | None
    cause_class: str | None = None
    diagnosis_mode: str | None = None
    fast_path: bool = False
    durations_sec: dict[str, float] = field(default_factory=dict)

    @property
    def detection_ts(self) -> datetime:
        return self.detected_at or self.opened_at

    @classmethod
    def from_api(cls, raw: dict[str, Any], events: list[dict[str, Any]] | None = None) -> Incident:
        opened = parse_ts(raw.get("opened_at"))
        if opened is None:
            msg = f"incident {raw.get('id')} has no opened_at"
            raise ValueError(msg)
        return cls(
            incident_id=str(raw["id"]),
            service=str(raw["service"]),
            state=str(raw["state"]),
            outcome=raw.get("outcome"),
            opened_at=opened,
            detected_at=parse_ts(raw.get("detected_at")),
            verified_at=parse_ts(raw.get("verified_at")),
            closed_at=parse_ts(raw.get("closed_at")),
            cause_class=raw.get("cause_class"),
            diagnosis_mode=raw.get("diagnosis_mode"),
            fast_path=bool(raw.get("fast_path", False)),
            durations_sec=state_durations(events or []),
        )


def state_durations(events: list[dict[str, Any]]) -> dict[str, float]:
    ordered = sorted(
        (e for e in events if parse_ts(e.get("at")) is not None),
        key=lambda e: parse_ts(e["at"]) or now_utc(),
    )
    totals: dict[str, float] = {}
    for prev, nxt in pairwise(ordered):
        start = parse_ts(prev["at"])
        end = parse_ts(nxt["at"])
        if start is None or end is None:
            continue
        state = str(prev["to_state"])
        totals[state] = totals.get(state, 0.0) + (end - start).total_seconds()
    return totals


def load_faults(path: Path) -> list[Fault]:
    if not path.exists():
        return []
    faults: list[Fault] = []
    with path.open("r", encoding="utf-8") as handle:
        for raw in handle:
            line = raw.strip()
            if line:
                faults.append(Fault.from_json(json.loads(line)))
    return faults


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "median": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 3),
        "median": round(statistics.median(values), 3),
        "p95": round(percentile(values, 0.95) or 0.0, 3),
        "max": round(max(values), 3),
    }


@dataclass
class Match:
    fault: Fault
    incident: Incident | None

    @property
    def mttd_sec(self) -> float | None:
        if self.incident is None:
            return None
        return (self.incident.detection_ts - self.fault.injected_at).total_seconds()

    @property
    def mttr_sec(self) -> float | None:
        if self.incident is None or self.incident.outcome != "resolved" or self.incident.verified_at is None:
            return None
        return (self.incident.verified_at - self.fault.injected_at).total_seconds()


def match_faults(faults: list[Fault], incidents: list[Incident]) -> list[Match]:
    by_service: dict[str, list[Incident]] = {}
    for inc in incidents:
        by_service.setdefault(inc.service, []).append(inc)
    for items in by_service.values():
        items.sort(key=lambda i: i.detection_ts)
    used: set[str] = set()
    matches: list[Match] = []
    for fault in sorted(faults, key=lambda f: f.injected_at):
        chosen: Incident | None = None
        for inc in by_service.get(fault.target, []):
            if inc.incident_id in used:
                continue
            if fault.covers(inc.detection_ts):
                chosen = inc
                used.add(inc.incident_id)
                break
        matches.append(Match(fault, chosen))
    return matches


def false_positives(faults: list[Fault], incidents: list[Incident]) -> list[Incident]:
    return [inc for inc in incidents if not any(f.covers(inc.detection_ts) for f in faults)]


def compute_metrics(faults: list[Fault], incidents: list[Incident]) -> dict[str, Any]:
    matches = match_faults(faults, incidents)
    fps = false_positives(faults, incidents)
    per_class: dict[str, Any] = {}
    for cls in FAULT_CLASSES:
        rows = [m for m in matches if m.fault.fault_class == cls]
        if not rows:
            continue
        mttd = [m.mttd_sec for m in rows if m.mttd_sec is not None]
        mttr = [m.mttr_sec for m in rows if m.mttr_sec is not None]
        per_class[cls] = {
            "faults": len(rows),
            "detected": len(mttd),
            "detection_rate": round(len(mttd) / len(rows), 4),
            "resolved": len(mttr),
            "mttd_sec": summary(mttd),
            "mttr_sec": summary(mttr),
            "outcomes": outcome_counts([m.incident for m in rows if m.incident]),
        }
    all_mttd = [m.mttd_sec for m in matches if m.mttd_sec is not None]
    all_mttr = [m.mttr_sec for m in matches if m.mttr_sec is not None]
    total_incidents = len(incidents)
    return {
        "faults": len(faults),
        "incidents": total_incidents,
        "detected": len(all_mttd),
        "detection_rate": round(len(all_mttd) / len(faults), 4) if faults else None,
        "mttd_sec": summary(all_mttd),
        "mttr_sec": summary(all_mttr),
        "false_positives": len(fps),
        "false_positive_rate": round(len(fps) / total_incidents, 4) if total_incidents else 0.0,
        "false_positive_ids": [i.incident_id for i in fps],
        "outcomes": outcome_counts(incidents),
        "per_class": per_class,
        "unmatched_fault_ids": [m.fault.fault_id for m in matches if m.incident is None],
    }


def outcome_counts(incidents: list[Incident]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for inc in incidents:
        key = inc.outcome or inc.state
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


class ArgusApi:
    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.client = httpx.Client(base_url=self.base_url, timeout=timeout)

    def health(self) -> dict[str, Any] | None:
        try:
            response = self.client.get("/api/health")
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        payload = response.json()
        return payload if isinstance(payload, dict) else {"raw": payload}

    def incidents(
        self, *, since: datetime | None = None, limit: int = 1000, state: str | None = None
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit}
        if state:
            params["state"] = state
        if since:
            params["since"] = since.isoformat()
        response = self.client.get("/api/incidents", params=params)
        response.raise_for_status()
        payload = response.json()
        rows = payload.get("items", payload) if isinstance(payload, dict) else payload
        return [r for r in rows if since is None or (parse_ts(r.get("opened_at")) or now_utc()) >= since]

    def incident(self, incident_id: str) -> dict[str, Any]:
        response = self.client.get(f"/api/incidents/{incident_id}")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    def stats(self) -> dict[str, Any]:
        response = self.client.get("/api/stats")
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    def incident_models(self, since: datetime) -> list[Incident]:
        items: list[Incident] = []
        for row in self.incidents(since=since):
            detail = self.incident(str(row["id"]))
            record = detail.get("incident", row)
            items.append(Incident.from_api(record, detail.get("events", [])))
        return items

    def wait_for_closed(
        self, service: str, since: datetime, timeout_sec: float, poll_sec: float = 2.0
    ) -> Incident | None:
        deadline = time.monotonic() + timeout_sec
        seen: Incident | None = None
        while time.monotonic() < deadline:
            for row in self.incidents(since=since):
                if row.get("service") != service:
                    continue
                detail = self.incident(str(row["id"]))
                seen = Incident.from_api(detail.get("incident", row), detail.get("events", []))
                if seen.state == "closed":
                    return seen
            time.sleep(poll_sec)
        return seen


def inject_fault(
    chaosctl: Path,
    *,
    fault_class: str,
    target: str,
    duration_sec: int,
    topology: Path,
    out: Path,
    run_id: str,
) -> subprocess.Popen[bytes]:
    args = [
        str(chaosctl),
        "inject",
        fault_class,
        "--target",
        target,
        "--duration",
        f"{duration_sec}s",
        "--topology",
        str(topology),
        "--out",
        str(out),
        "--run",
        run_id,
    ]
    return subprocess.Popen(args, stdout=sys.stdout, stderr=sys.stderr)


def wait_process(proc: subprocess.Popen[bytes], timeout_sec: float) -> int:
    try:
        return proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        proc.kill()
        return -1


def ensure_chaosctl(path: Path) -> Path:
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd_dir = Path(__file__).resolve().parent.parent / "cmd"
    subprocess.run(["go", "build", "-o", str(path.resolve()), "./chaosctl"], cwd=cmd_dir, check=True)
    return path


def read_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else {}


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")


def merge_checkpoint(existing: dict[str, Any], update: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    done = {str(d["fault_id"]): d for d in existing.get("done", [])}
    for row in update.get("done", []):
        done[str(row["fault_id"])] = row
    merged["done"] = sorted(done.values(), key=lambda d: int(d.get("index", 0)))
    for key, value in update.items():
        if key != "done":
            merged[key] = value
    return merged


def safety_limits_in_use(health: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    warnings: list[str] = []
    limits: dict[str, Any] = {}
    source = (health or {}).get("settings") or (health or {}).get("safety") or {}
    for key, expected in CAMPAIGN_SAFETY_LIMITS.items():
        value: Any = None
        for candidate in (key, key.lower()):
            if candidate in source:
                value = source[candidate]
                break
        if value is None:
            value = os.environ.get(key)
            warnings.append(f"{key} not reported by /api/health; recorded from local env ({value!r})")
        limits[key] = value
        if value is not None and str(value) != str(expected):
            warnings.append(f"{key}={value!r} but the campaign expects {expected}")
    return limits, warnings


def llm_mode(health: dict[str, Any] | None) -> str:
    for key in ("llm_provider", "llm", "mode"):
        value = (health or {}).get(key)
        if isinstance(value, str) and value:
            return value
    settings = (health or {}).get("settings") or {}
    for key in ("llm_provider", "LLM_PROVIDER"):
        if settings.get(key):
            return str(settings[key])
    return os.environ.get("LLM_PROVIDER", "unknown")


def fault_plan(
    total: int, classes: tuple[str, ...] = FAULT_CLASSES, services: tuple[str, ...] = TARGET_SERVICES
) -> list[tuple[int, str, str]]:
    plan: list[tuple[int, str, str]] = []
    for index in range(total):
        plan.append((index, classes[index % len(classes)], services[(index // len(classes)) % len(services)]))
    return plan


def as_dict(obj: Any) -> dict[str, Any]:
    return asdict(obj)
