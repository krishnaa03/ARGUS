import pytest

from argus.learner import stats
from argus.shared.models import Outcome


class FakeRepo:
    def __init__(self):
        self.calls = []
        self.rows = [
            {"runbook_id": "clear_fault", "service": "orders", "successes": 3, "failures": 1},
            {"runbook_id": "restart_container", "service": "payments", "successes": 0, "failures": 0},
        ]

    async def record(self, conn, runbook_id, service, *, success):
        self.calls.append((runbook_id, service, success))

    async def all(self, conn):
        return self.rows


@pytest.mark.parametrize(
    ("outcome", "runbook", "expected"),
    [
        (Outcome.resolved, "clear_fault", True),
        (Outcome.rolled_back, "clear_fault", True),
        (Outcome.escalated, "clear_fault", True),
        (Outcome.false_positive, "clear_fault", False),
        (Outcome.resolved, None, False),
        (Outcome.resolved, "", False),
    ],
)
async def test_record_outcome_accounting(outcome, runbook, expected):
    repo = FakeRepo()
    assert await stats.record_outcome(repo, None, runbook, "orders", outcome) is expected
    if expected:
        assert repo.calls == [(runbook, "orders", outcome is Outcome.resolved)]
    else:
        assert repo.calls == []


async def test_summary_adds_success_rate():
    rows = await stats.summary(FakeRepo(), None)
    assert rows[0]["success_rate"] == 0.75
    assert rows[1]["success_rate"] is None
    assert stats.success_rate(0, 0) is None
