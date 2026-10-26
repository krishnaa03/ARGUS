from datetime import UTC, datetime
from uuid import uuid4

from argus.learner import postmortem
from argus.shared.models import Outcome
from tests.unit.learner.conftest import make_closed


def test_render_and_write_postmortem(closed, events, tmp_path):
    anomalies = [
        {
            "service": "orders",
            "signal": "rss",
            "dependency": None,
            "value": 6.2e8,
            "baseline": 8e7,
            "zscore": 4.1,
            "first_breach_at": datetime(2026, 10, 27, 10, 0, tzinfo=UTC),
        }
    ]
    diagnoses = [
        {
            "mode": "heuristic",
            "confidence": 0.9,
            "winner": 0,
            "false_positive": False,
            "hypotheses": [
                {"role": "primary", "cause_class": "memory_leak", "cause_service": "orders", "rationale": "rss rises"},
                {"role": "advocate", "cause_class": "cpu_spike", "cause_service": "orders", "rationale": "alt"},
            ],
            "scores": [
                {"evidence_coverage": 40, "temporal_order": 30, "graph_plausibility": 30, "total": 100},
                {"evidence_coverage": 0, "temporal_order": 30, "graph_plausibility": 30, "total": 60},
            ],
        }
    ]
    executions = [
        {
            "runbook_id": "clear_fault",
            "target": "orders",
            "status": "verified",
            "started_at": datetime(2026, 10, 27, 10, 0, 20, tzinfo=UTC),
            "finished_at": None,
        }
    ]
    inputs = postmortem.PostmortemInputs(
        closed=closed, events=events, anomalies=anomalies, diagnoses=diagnoses, executions=executions
    )
    text = postmortem.render(inputs)
    assert text.startswith("# Postmortem: orders — memory_leak (resolved)")
    assert "| detected | triaged |" in text
    assert "| orders | rss |" in text
    assert "| H1 | primary | memory_leak | orders | 40.0 | 30 | 30 | 100.0 |" in text
    assert "| clear_fault | orders | verified |" in text
    assert "| diagnosing | 3.5 |" in text
    assert "## Summary" in text
    path = postmortem.write(inputs, tmp_path / "pm")
    assert path == tmp_path / "pm" / f"{closed.incident_id}.md"
    assert path.read_text() == text


def test_render_handles_empty_sections():
    closed = make_closed(
        cause_class=None, runbook_id=None, severity=None, outcome=Outcome.escalated, mode=None, durations_sec={}
    )
    text = postmortem.render(postmortem.PostmortemInputs(closed=closed))
    assert "undiagnosed" in text
    assert "No anomalies were recorded" in text
    assert "No diagnosis was produced" in text
    assert "No remediation was executed" in text


def test_summary_mentions_fast_path_and_signals():
    closed = make_closed(fast_path=True)
    inputs = postmortem.PostmortemInputs(
        closed=closed,
        anomalies=[
            {"signal": "dependency_errors", "dependency": "postgres"},
            {"signal": "error_rate", "dependency": None},
        ],
    )
    summary = postmortem.summarize(inputs)
    assert "dependency_errors:postgres, error_rate" in summary
    assert "memory fast path" in summary
    assert summary.endswith(".")
    assert str(uuid4()) not in summary
