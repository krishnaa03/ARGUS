from datetime import UTC, datetime
from uuid import uuid4

import pytest
from nats.js.api import AckPolicy, ConsumerConfig

from argus.learner.memory import MemoryEntry
from argus.shared.bus import Bus, Subjects
from argus.shared.models import CauseClass, EvidenceRequest, MemoryQuery, MemoryReply, Outcome, Severity

from .conftest import BusPool, Swarm, wait_for

pytestmark = pytest.mark.integration


async def test_bus_dead_letters_invalid_messages(pool: BusPool, control: Bus) -> None:
    handled: list[EvidenceRequest] = []

    async def _handler(msg: EvidenceRequest) -> None:
        handled.append(msg)

    consumer = await pool.bus("dlqtest")
    consumer.subscribe(Subjects.INCIDENT_EVIDENCE, EvidenceRequest, _handler, name="evidence")
    await control.js.publish(Subjects.INCIDENT_EVIDENCE, b'{"not": "an evidence request"}')
    good = EvidenceRequest(
        source_agent="test",
        incident_id=uuid4(),
        service="orders",
        window_start=datetime.now(tz=UTC),
        window_end=datetime.now(tz=UTC),
    )
    await control.publish(Subjects.INCIDENT_EVIDENCE, good)

    async def _one_handled() -> bool:
        return len(handled) == 1

    await wait_for(_one_handled, timeout=15)
    assert handled[0].msg_id == good.msg_id

    sub = await control.js.pull_subscribe(
        Subjects.dlq("dlqtest"),
        durable="test-dlq-reader",
        stream="DLQ",
        config=ConsumerConfig(ack_policy=AckPolicy.EXPLICIT, filter_subject=Subjects.dlq("dlqtest")),
    )
    msgs = await sub.fetch(batch=1, timeout=10)
    assert len(msgs) == 1
    dead = msgs[0]
    await dead.ack()
    assert dead.data == b'{"not": "an evidence request"}'
    assert dead.headers is not None
    assert dead.headers["Argus-Dlq-Reason"] == "validation"
    assert dead.headers["Argus-Dlq-Subject"] == Subjects.INCIDENT_EVIDENCE
    assert "Nats-Msg-Id" not in dead.headers

    info = await control.js.consumer_info("INCIDENTS", "dlqtest-evidence")
    assert info.num_ack_pending == 0


async def test_memory_query_roundtrip(swarm: Swarm, control: Bus) -> None:
    await swarm.start_learner()
    summary = "Incident on orders; root cause class memory_leak; signals rss; runbook clear_fault; outcome resolved"
    incident_id = uuid4()
    swarm.memory.add(
        MemoryEntry(
            incident_id=incident_id,
            summary=summary,
            service="orders",
            cause_class=CauseClass.memory_leak,
            runbook_id="clear_fault",
            outcome=Outcome.resolved,
            severity=Severity.sev2,
            opened_at=datetime.now(tz=UTC),
            postmortem_path="docs/postmortems/x.md",
        )
    )
    raw = await control.request(Subjects.MEMORY_QUERY, MemoryQuery(service="orders", text=summary, k=3), timeout=5.0)
    assert raw is not None
    reply = MemoryReply.model_validate_json(raw)
    assert reply.enabled is True
    assert len(reply.hits) == 1
    hit = reply.hits[0]
    assert hit.incident_id == incident_id
    assert hit.similarity >= 0.9
    assert hit.cause_class is CauseClass.memory_leak
    assert hit.runbook_id == "clear_fault"

    other = await control.request(
        Subjects.MEMORY_QUERY, MemoryQuery(service="payments", text="payments latency injection", k=3), timeout=5.0
    )
    assert other is not None
    assert MemoryReply.model_validate_json(other).hits[0].similarity < 0.9

    swarm.memory.enabled = False
    raw_disabled = await control.request(
        Subjects.MEMORY_QUERY, MemoryQuery(service="orders", text=summary, k=3), timeout=5.0
    )
    assert raw_disabled is not None
    disabled = MemoryReply.model_validate_json(raw_disabled)
    assert disabled.enabled is False
    assert disabled.hits == []


async def test_request_without_responder_returns_none(control: Bus) -> None:
    raw = await control.request(Subjects.MEMORY_QUERY, MemoryQuery(service="orders", text="x"), timeout=0.5)
    assert raw is None
