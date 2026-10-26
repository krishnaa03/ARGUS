from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from itertools import pairwise
from uuid import UUID, uuid4

from argus.shared.models import IncidentEventRecord, IncidentRecord, State


class FakeDb:
    def __init__(self):
        self.claimed = set()

    @asynccontextmanager
    async def transaction(self):
        yield None

    @asynccontextmanager
    async def connection(self):
        yield None

    async def claim_message(self, conn, msg_id, agent):
        key = (msg_id, agent)
        if key in self.claimed:
            return False
        self.claimed.add(key)
        return True


class FakeIncidentRepo:
    def __init__(self):
        self.rows: dict[UUID, IncidentRecord] = {}
        self.event_rows: list[IncidentEventRecord] = []
        self._event_id = 0

    def _put(self, record: IncidentRecord) -> IncidentRecord:
        self.rows[record.id] = record
        return record

    async def open_incident_for(self, conn, service):
        found = [r for r in self.rows.values() if r.service == service and r.state is not State.closed]
        return max(found, key=lambda r: r.opened_at) if found else None

    async def open_incidents(self, conn):
        return sorted((r for r in self.rows.values() if r.state is not State.closed), key=lambda r: r.opened_at)

    async def recently_closed_for(self, conn, service, since):
        found = [
            r
            for r in self.rows.values()
            if r.service == service and r.state is State.closed and r.closed_at and r.closed_at >= since
        ]
        return max(found, key=lambda r: r.closed_at) if found else None

    async def get(self, conn, incident_id, *, for_update=False):
        return self.rows.get(incident_id)

    async def create(self, conn, *, service, root_service, opened_at, deadline_at, incident_id=None):
        record = IncidentRecord(
            id=incident_id or uuid4(),
            service=service,
            root_service=root_service,
            state=State.detected,
            severity=None,
            outcome=None,
            opened_at=opened_at,
            updated_at=opened_at,
            closed_at=None,
            deadline_at=deadline_at,
            cause_class=None,
            runbook_id=None,
            confidence=None,
            needs_human=False,
            fast_path=False,
            diagnosis_mode=None,
        )
        await self.add_event(conn, record.id, None, State.detected, "orchestrator", opened_at, {})
        return self._put(record)

    async def transition(
        self,
        conn,
        incident_id,
        *,
        from_state,
        to_state,
        by_agent,
        at,
        deadline_at,
        outcome=None,
        severity=None,
        payload=None,
        fields=None,
    ):
        record = self.rows.get(incident_id)
        if record is None or record.state is not from_state:
            return 0
        updates = {"state": to_state, "updated_at": at, "deadline_at": deadline_at}
        if outcome is not None:
            updates["outcome"] = outcome
            updates["closed_at"] = at
        if severity is not None:
            updates["severity"] = severity
        for key, value in (fields or {}).items():
            if key in IncidentRecord.model_fields:
                updates[key] = value
        self._put(IncidentRecord.model_validate({**record.model_dump(), **updates}))
        await self.add_event(conn, incident_id, from_state, to_state, by_agent, at, payload or {})
        return 1

    async def add_event(self, conn, incident_id, from_state, to_state, by_agent, at, payload):
        self._event_id += 1
        self.event_rows.append(
            IncidentEventRecord(
                id=self._event_id,
                incident_id=incident_id,
                from_state=from_state,
                to_state=to_state,
                by_agent=by_agent,
                at=at,
                payload=payload,
            )
        )

    async def set_fields(self, conn, incident_id, **fields):
        record = self.rows[incident_id]
        known = {k: v for k, v in fields.items() if k in IncidentRecord.model_fields}
        self._put(IncidentRecord.model_validate({**record.model_dump(), **known}))

    async def past_deadline(self, conn, now):
        return [
            r
            for r in self.rows.values()
            if r.state is not State.closed and r.deadline_at is not None and r.deadline_at <= now
        ]

    async def events(self, conn, incident_id):
        return [e for e in self.event_rows if e.incident_id == incident_id]

    async def durations(self, conn, incident_id):
        events = await self.events(conn, incident_id)
        totals = {}
        for prev, nxt in pairwise(events):
            totals[prev.to_state] = totals.get(prev.to_state, 0.0) + (nxt.at - prev.at).total_seconds()
        return totals


class FakeAnomalyRepo:
    def __init__(self):
        self.rows = []

    async def insert(self, conn, **kwargs):
        self.rows.append(kwargs)


class FakeProposalRepo:
    def __init__(self):
        self.inserted = []
        self.decided = []

    async def insert(self, conn, **kwargs):
        self.inserted.append(kwargs)

    async def decide(self, conn, **kwargs):
        self.decided.append(kwargs)


class FakeBus:
    def __init__(self):
        self.published = []

    async def publish(self, subject, message):
        self.published.append((subject, message))

    def subjects(self):
        return [s for s, _ in self.published]

    def of(self, model):
        return [m for _, m in self.published if isinstance(m, model)]


class Clock:
    def __init__(self, start: datetime):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now = self.now + timedelta(seconds=seconds)
        return self.now
