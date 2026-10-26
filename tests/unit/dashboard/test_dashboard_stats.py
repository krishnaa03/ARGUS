from datetime import timedelta

from argus.dashboard.stats import StatsRepo

from .conftest import NOW


class Result:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def first(self):
        return self.rows[0] if self.rows else None


class ScriptedConn:
    def __init__(self, results):
        self.results = list(results)
        self.statements = []

    async def execute(self, statement, params=None):
        self.statements.append((str(statement), params))
        return self.results.pop(0)


class FakeRunbookStats:
    async def all(self, conn):
        return [{"runbook_id": "clear_fault", "service": "orders", "successes": 4, "failures": 1}]


async def test_summary_shapes_rows():
    repo = StatsRepo.__new__(StatsRepo)
    repo.runbooks = FakeRunbookStats()
    conn = ScriptedConn(
        [
            Result([("closed", 3), ("proposed", 1)]),
            Result([("resolved", 2), ("escalated", 1)]),
            Result([(7.25, 41.0, 4)]),
        ]
    )
    since = NOW - timedelta(hours=1)
    summary = await repo.summary(conn, since=since)
    assert summary["by_state"] == {"closed": 3, "proposed": 1}
    assert summary["by_outcome"] == {"resolved": 2, "escalated": 1}
    assert summary["mttd_sec"] == 7.25
    assert summary["mttr_sec"] == 41.0
    assert summary["incidents"] == 4
    assert summary["runbooks"][0]["runbook_id"] == "clear_fault"
    assert summary["since"] == since.isoformat()
    assert conn.statements[2][1] == {"since": since}
    assert "verified_at - i.detected_at" in conn.statements[2][0]


async def test_summary_handles_empty_timing():
    repo = StatsRepo.__new__(StatsRepo)
    repo.runbooks = FakeRunbookStats()
    conn = ScriptedConn([Result([]), Result([]), Result([(None, None, 0)])])
    summary = await repo.summary(conn)
    assert summary["mttd_sec"] is None
    assert summary["mttr_sec"] is None
    assert summary["incidents"] == 0
