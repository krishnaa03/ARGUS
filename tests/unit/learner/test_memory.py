from datetime import UTC, datetime
from uuid import uuid4

import pytest

from argus.learner.memory import IncidentMemory, MemoryEntry, chroma_collection
from argus.shared.embeddings import FakeEmbedder, cosine
from argus.shared.models import CauseClass, MemoryQuery, MemoryReply, Outcome, Severity

SUMMARY_ORDERS = (
    "Incident on orders; root cause class memory_leak; signals rss; runbook clear_fault; "
    "outcome resolved; severity sev2."
)
SUMMARY_PAYMENTS = (
    "Incident on payments; root cause class error_burst; signals error_rate, log_errors; "
    "runbook clear_fault; outcome resolved; severity sev3."
)


class InMemoryCollection:
    def __init__(self):
        self.rows = {}

    def upsert(self, *, ids, embeddings, documents, metadatas):
        for i, e, d, m in zip(ids, embeddings, documents, metadatas, strict=True):
            self.rows[i] = (e, d, m)

    def query(self, *, query_embeddings, n_results, include):
        q = query_embeddings[0]
        ranked = sorted(self.rows.items(), key=lambda kv: -cosine(q, kv[1][0]))[:n_results]
        return {
            "ids": [[k for k, _ in ranked]],
            "metadatas": [[v[2] for _, v in ranked]],
            "distances": [[1 - cosine(q, v[0]) for _, v in ranked]],
        }

    def count(self):
        return len(self.rows)


def entry(**overrides) -> MemoryEntry:
    base = {
        "incident_id": uuid4(),
        "summary": SUMMARY_ORDERS,
        "service": "orders",
        "cause_class": CauseClass.memory_leak,
        "runbook_id": "clear_fault",
        "outcome": Outcome.resolved,
        "severity": Severity.sev2,
        "opened_at": datetime(2026, 10, 27, tzinfo=UTC),
        "postmortem_path": "docs/postmortems/a.md",
    }
    base.update(overrides)
    return MemoryEntry(**base)


@pytest.fixture(params=["inmemory", "chroma"])
def memory(request, tmp_path):
    collection = InMemoryCollection() if request.param == "inmemory" else chroma_collection(tmp_path / "chroma")
    return IncidentMemory(collection, FakeEmbedder())


def test_add_and_query_round_trip(memory):
    assert memory.query("orders", "anything") == []
    a = entry()
    b = entry(
        service="payments",
        cause_class=CauseClass.error_burst,
        summary=SUMMARY_PAYMENTS,
        severity=Severity.sev3,
    )
    memory.add(a)
    memory.add(b)
    memory.add(a)
    assert memory.count() == 2
    hits = memory.query(
        "orders",
        SUMMARY_ORDERS,
        k=3,
    )
    assert [h.incident_id for h in hits] == [a.incident_id, b.incident_id]
    assert hits[0].similarity == pytest.approx(1.0, abs=1e-6)
    assert hits[0].cause_class is CauseClass.memory_leak
    assert hits[0].severity is Severity.sev2
    assert hits[0].postmortem_path == "docs/postmortems/a.md"
    assert hits[1].similarity < hits[0].similarity
    assert memory.queries == 2
    assert memory.hits == 1


def test_query_prefers_same_service_then_similarity(memory):
    a = entry(service="payments", summary="service orders; signals rss")
    b = entry(service="orders", summary="service orders; signals rss, latency_p95")
    memory.add(a)
    memory.add(b)
    hits = memory.query("orders", "service orders; signals rss", k=2)
    assert hits[0].incident_id == b.incident_id


async def test_responder_enabled_and_disabled(memory):
    memory.add(entry())
    raw = MemoryQuery(service="orders", text="service orders memory_leak rss", k=3).model_dump_json().encode()
    reply = MemoryReply.model_validate_json((await memory.respond(raw)).model_dump_json())
    assert reply.enabled is True
    assert len(reply.hits) == 1
    memory.enabled = False
    reply = await memory.respond(raw)
    assert reply.enabled is False
    assert reply.hits == []


async def test_responder_swallows_backend_errors(tmp_path):
    class Broken(InMemoryCollection):
        def query(self, **kwargs):
            raise RuntimeError("index corrupt")

    memory = IncidentMemory(Broken(), FakeEmbedder())
    memory.add(entry())
    reply = await memory.respond(MemoryQuery(service="orders", text="x").model_dump_json().encode())
    assert reply.hits == []
    assert reply.enabled is True


def test_invalid_metadata_rows_are_skipped():
    collection = InMemoryCollection()
    memory = IncidentMemory(collection, FakeEmbedder())
    collection.rows["not-a-uuid"] = (FakeEmbedder().embed(["x"])[0], "x", {"service": "orders"})
    assert memory.query("orders", "x") == []
