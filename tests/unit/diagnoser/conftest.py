import json
from collections.abc import Callable
from pathlib import Path

import pytest

from argus.diagnoser.evidence import Evidence
from argus.shared.settings import Settings
from argus.shared.topology import Topology

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests" / "fixtures"


@pytest.fixture(scope="session")
def topology() -> Topology:
    return Topology.load(ROOT / "infra" / "topology.yaml")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        topology_path=ROOT / "infra" / "topology.yaml",
        llm_provider="heuristic",
        embeddings_provider="fake",
        chroma_path=tmp_path / "chroma",
        postmortem_dir=tmp_path / "postmortems",
        prometheus_url="http://prom.test",
        loki_url="http://loki.test",
        llm_timeout_sec=1.0,
    )


@pytest.fixture
def load_evidence() -> Callable[[str], Evidence]:
    def _load(name: str) -> Evidence:
        return Evidence.model_validate(json.loads((FIXTURES / "evidence" / f"{name}.json").read_text()))

    return _load


@pytest.fixture
def load_llm_json() -> Callable[[str], dict[str, object]]:
    def _load(name: str) -> dict[str, object]:
        data: dict[str, object] = json.loads((FIXTURES / "llm" / f"{name}.json").read_text())
        return data

    return _load
