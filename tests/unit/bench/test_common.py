import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from common import (
    Fault,
    Incident,
    compute_metrics,
    false_positives,
    fault_plan,
    load_faults,
    match_faults,
    merge_checkpoint,
    percentile,
    state_durations,
)

T0 = datetime(2026, 10, 27, 12, 0, tzinfo=UTC)


def fault(idx: int, cls: str, target: str, at: datetime, duration: int = 45) -> Fault:
    return Fault(f"f{idx}", "run", cls, target, at, at + timedelta(seconds=duration))


def incident(
    idx: int, service: str, detected: datetime, *, outcome: str | None = "resolved", verified_after: float = 30.0
) -> Incident:
    return Incident(
        incident_id=f"i{idx}",
        service=service,
        state="closed" if outcome else "diagnosing",
        outcome=outcome,
        opened_at=detected,
        detected_at=detected,
        verified_at=detected + timedelta(seconds=verified_after) if outcome == "resolved" else None,
        closed_at=detected + timedelta(seconds=verified_after + 1) if outcome else None,
    )


def test_mttd_and_mttr_match_same_service_in_window() -> None:
    f = fault(1, "cpu_spike", "orders", T0)
    i = incident(1, "orders", T0 + timedelta(seconds=7), verified_after=40)
    matches = match_faults([f], [i])
    assert matches[0].incident is i
    assert matches[0].mttd_sec == 7
    assert matches[0].mttr_sec == 47


def test_mttr_only_for_resolved() -> None:
    f = fault(1, "cpu_spike", "orders", T0)
    i = incident(1, "orders", T0 + timedelta(seconds=3), outcome="escalated")
    m = match_faults([f], [i])[0]
    assert m.mttd_sec == 3
    assert m.mttr_sec is None


def test_incident_on_other_service_is_not_matched_but_not_fp() -> None:
    f = fault(1, "dependency_outage", "inventory", T0)
    symptom = incident(1, "orders", T0 + timedelta(seconds=9))
    assert match_faults([f], [symptom])[0].incident is None
    assert false_positives([f], [symptom]) == []


def test_fp_outside_every_window_including_grace() -> None:
    f = fault(1, "error_burst", "payments", T0, duration=45)
    inside_grace = incident(1, "api-gateway", T0 + timedelta(seconds=45 + 59))
    outside = incident(2, "payments", T0 + timedelta(seconds=45 + 61))
    assert [i.incident_id for i in false_positives([f], [inside_grace, outside])] == ["i2"]


def test_each_incident_matched_once() -> None:
    f1 = fault(1, "cpu_spike", "orders", T0)
    f2 = fault(2, "cpu_spike", "orders", T0 + timedelta(seconds=20))
    i1 = incident(1, "orders", T0 + timedelta(seconds=5))
    i2 = incident(2, "orders", T0 + timedelta(seconds=26))
    matches = match_faults([f1, f2], [i1, i2])
    assert [m.incident.incident_id for m in matches if m.incident] == ["i1", "i2"]


def test_percentile_interpolates() -> None:
    assert percentile([], 0.95) is None
    assert percentile([5.0], 0.95) == 5.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert percentile(list(map(float, range(1, 101))), 0.95) == pytest.approx(95.05)


def test_compute_metrics_shape() -> None:
    faults = [fault(1, "cpu_spike", "orders", T0), fault(2, "memory_leak", "payments", T0 + timedelta(minutes=2))]
    incidents = [
        incident(1, "orders", T0 + timedelta(seconds=6), verified_after=30),
        incident(2, "payments", T0 + timedelta(minutes=2, seconds=31), verified_after=20),
        incident(3, "inventory", T0 + timedelta(minutes=10)),
    ]
    m = compute_metrics(faults, incidents)
    assert m["faults"] == 2
    assert m["incidents"] == 3
    assert m["detected"] == 2
    assert m["mttd_sec"]["mean"] == pytest.approx((6 + 31) / 2)
    assert m["mttr_sec"]["mean"] == pytest.approx((36 + 51) / 2)
    assert m["false_positives"] == 1
    assert m["false_positive_rate"] == pytest.approx(1 / 3, abs=1e-4)
    assert set(m["per_class"]) == {"cpu_spike", "memory_leak"}
    assert m["per_class"]["cpu_spike"]["detection_rate"] == 1.0
    assert m["outcomes"] == {"resolved": 3}


def test_state_durations_from_events() -> None:
    events = [
        {"to_state": "detected", "at": T0.isoformat()},
        {"to_state": "triaged", "at": (T0 + timedelta(seconds=2)).isoformat()},
        {"to_state": "diagnosing", "at": (T0 + timedelta(seconds=3)).isoformat()},
        {"to_state": "proposed", "at": (T0 + timedelta(seconds=15)).isoformat()},
    ]
    d = state_durations(events)
    assert d == {"detected": 2.0, "triaged": 1.0, "diagnosing": 12.0}


def test_load_faults_and_window(tmp_path: Path) -> None:
    path = tmp_path / "faults.jsonl"
    row = {
        "fault_id": "a",
        "run_id": "r",
        "class": "container_kill",
        "target": "orders",
        "injected_at": "2026-10-27T12:00:00Z",
        "cleared_at": None,
        "cleared_by": None,
        "params": {},
    }
    path.write_text(json.dumps(row) + "\n\n")
    loaded = load_faults(path)
    assert len(loaded) == 1
    assert loaded[0].window_end == T0 + timedelta(seconds=180)
    assert load_faults(tmp_path / "missing.jsonl") == []


def test_fault_plan_cycles_classes_then_services() -> None:
    plan = fault_plan(14)
    assert plan[0] == (0, "container_kill", "api-gateway")
    assert plan[5] == (5, "dependency_outage", "api-gateway")
    assert plan[6] == (6, "container_kill", "orders")
    assert plan[13] == (13, "cpu_spike", "inventory")
    classes = [c for _, c, _ in fault_plan(510)]
    assert all(classes.count(c) == 85 for c in set(classes))


def test_merge_checkpoint_dedupes_by_fault_id_and_keeps_order() -> None:
    existing = {"run_id": "r", "done": [{"fault_id": "r-0001", "index": 1}, {"fault_id": "r-0000", "index": 0}]}
    update = {
        "done": [{"fault_id": "r-0001", "index": 1, "incident_id": "x"}, {"fault_id": "r-0002", "index": 2}],
        "quiet": 1,
    }
    merged = merge_checkpoint(existing, update)
    assert [d["index"] for d in merged["done"]] == [0, 1, 2]
    assert merged["done"][1]["incident_id"] == "x"
    assert merged["quiet"] == 1
    assert merged["run_id"] == "r"
