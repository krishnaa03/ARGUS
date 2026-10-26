from pathlib import Path

import pytest

from argus.shared.settings import Settings
from argus.shared.topology import Topology

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def topology() -> Topology:
    return Topology.load(REPO_ROOT / "infra" / "topology.yaml")


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        llm_provider="fake",
        embeddings_provider="fake",
        topology_path=REPO_ROOT / "infra" / "topology.yaml",
        argus_memory_enabled=True,
    )
