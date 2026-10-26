from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from uuid import UUID

from pydantic import BaseModel

from argus.shared.embeddings import Embedder
from argus.shared.logging import get_logger
from argus.shared.models import CauseClass, MemoryHit, MemoryQuery, MemoryReply, Outcome, Severity

log = get_logger(__name__)

COLLECTION = "incidents"


class MemoryEntry(BaseModel):
    incident_id: UUID
    summary: str
    service: str
    cause_class: CauseClass
    runbook_id: str
    outcome: Outcome
    severity: Severity
    opened_at: datetime
    postmortem_path: str

    def metadata(self) -> dict[str, str]:
        return {
            "service": self.service,
            "cause_class": self.cause_class.value,
            "runbook_id": self.runbook_id,
            "outcome": self.outcome.value,
            "sev": self.severity.value,
            "opened_at": self.opened_at.isoformat(),
            "postmortem_path": self.postmortem_path,
        }


class VectorCollection(Protocol):
    def upsert(
        self, *, ids: list[str], embeddings: list[list[float]], documents: list[str], metadatas: list[dict[str, str]]
    ) -> Any: ...

    def query(self, *, query_embeddings: list[list[float]], n_results: int, include: list[str]) -> Any: ...

    def count(self) -> int: ...


class ChromaCollection:
    def __init__(self, path: Path) -> None:
        import chromadb

        client = chromadb.PersistentClient(path=str(path))
        self._collection: Any = client.get_or_create_collection(COLLECTION, metadata={"hnsw:space": "cosine"})

    def upsert(
        self, *, ids: list[str], embeddings: list[list[float]], documents: list[str], metadatas: list[dict[str, str]]
    ) -> Any:
        return self._collection.upsert(ids=ids, embeddings=embeddings, documents=documents, metadatas=metadatas)

    def query(self, *, query_embeddings: list[list[float]], n_results: int, include: list[str]) -> Any:
        return self._collection.query(query_embeddings=query_embeddings, n_results=n_results, include=include)

    def count(self) -> int:
        return int(self._collection.count())


def chroma_collection(path: Path) -> VectorCollection:
    return ChromaCollection(path)


class IncidentMemory:
    def __init__(self, collection: VectorCollection, embedder: Embedder, *, enabled: bool = True) -> None:
        self.collection = collection
        self.embedder = embedder
        self.enabled = enabled
        self.queries = 0
        self.hits = 0

    def count(self) -> int:
        return int(self.collection.count())

    def add(self, entry: MemoryEntry) -> None:
        vector = self.embedder.embed([entry.summary])[0]
        self.collection.upsert(
            ids=[str(entry.incident_id)],
            embeddings=[vector],
            documents=[entry.summary],
            metadatas=[entry.metadata()],
        )

    def query(self, service: str, text: str, k: int = 3) -> list[MemoryHit]:
        self.queries += 1
        if self.count() == 0:
            return []
        vector = self.embedder.embed([text])[0]
        result = self.collection.query(
            query_embeddings=[vector],
            n_results=min(k, self.count()),
            include=["metadatas", "distances"],
        )
        hits = [
            hit
            for hit in (
                _to_hit(i, m, d)
                for i, m, d in zip(result["ids"][0], result["metadatas"][0], result["distances"][0], strict=True)
            )
            if hit is not None
        ]
        hits.sort(key=lambda h: (h.service != service, -h.similarity))
        if hits:
            self.hits += 1
        return hits[:k]

    async def respond(self, raw: bytes) -> MemoryReply:
        if not self.enabled:
            return MemoryReply(hits=[], enabled=False)
        query = MemoryQuery.model_validate_json(raw)
        try:
            hits = self.query(query.service, query.text, query.k)
        except Exception:
            log.warning("memory_query_failed", exc_info=True)
            hits = []
        return MemoryReply(hits=hits, enabled=True)


def _to_hit(incident_id: str, metadata: dict[str, Any], distance: float) -> MemoryHit | None:
    try:
        return MemoryHit(
            incident_id=UUID(incident_id),
            similarity=max(0.0, min(1.0, 1.0 - float(distance))),
            service=str(metadata["service"]),
            cause_class=CauseClass(metadata["cause_class"]),
            runbook_id=str(metadata["runbook_id"]),
            outcome=Outcome(metadata["outcome"]),
            severity=Severity(metadata["sev"]),
            opened_at=datetime.fromisoformat(str(metadata["opened_at"])),
            postmortem_path=str(metadata.get("postmortem_path", "")),
        )
    except (KeyError, ValueError):
        log.warning("memory_hit_invalid", incident_id=incident_id)
        return None
