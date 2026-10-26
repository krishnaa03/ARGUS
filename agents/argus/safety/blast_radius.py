from dataclasses import dataclass

from argus.shared.topology import Topology


@dataclass(frozen=True)
class BlastRadius:
    target: str
    impacted: tuple[str, ...]
    radius: float


def compute(topology: Topology, target: str) -> BlastRadius:
    if target not in topology.graph:
        return BlastRadius(target=target, impacted=(target,), radius=1.0)
    impacted = tuple(sorted(topology.impacted_by(target)))
    return BlastRadius(target=target, impacted=impacted, radius=topology.blast_radius(target))
