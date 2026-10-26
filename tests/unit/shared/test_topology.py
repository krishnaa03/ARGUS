from pathlib import Path

import pytest

from argus.shared.topology import Topology

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def topo() -> Topology:
    return Topology.load(ROOT / "infra" / "topology.yaml")


def test_local_and_compose_topologies_agree(topo: Topology) -> None:
    local = Topology.load(ROOT / "infra" / "topology.local.yaml")
    assert set(local.services) == set(topo.services)
    assert local.proxies == topo.proxies
    assert local.banned == topo.banned


def test_graph_only_contains_referenced_infrastructure(topo: Topology) -> None:
    assert topo.node_count == 6
    assert set(topo.graph.nodes) == {"api-gateway", "orders", "inventory", "payments", "postgres", "redis"}


@pytest.mark.parametrize(
    ("service", "radius", "impacted"),
    [
        ("api-gateway", 1 / 6, {"api-gateway"}),
        ("orders", 2 / 6, {"api-gateway", "orders"}),
        ("inventory", 3 / 6, {"api-gateway", "orders", "inventory"}),
        ("payments", 3 / 6, {"api-gateway", "orders", "payments"}),
    ],
)
def test_blast_radius(topo: Topology, service: str, radius: float, impacted: set[str]) -> None:
    assert topo.impacted_by(service) == impacted
    assert topo.blast_radius(service) == pytest.approx(radius)


def test_banned_nodes(topo: Topology) -> None:
    for name in ("postgres", "redis", "nats", "prometheus", "loki", "toxiproxy"):
        assert topo.is_banned(name)
    for name in topo.service_names:
        assert not topo.is_banned(name)


def test_dependencies_and_siblings(topo: Topology) -> None:
    assert topo.dependencies_of("api-gateway") == {"orders", "inventory", "payments", "postgres", "redis"}
    assert topo.direct_dependencies_of("orders") == {"inventory", "payments", "postgres"}
    assert "payments" in topo.siblings_of("inventory")
    assert "inventory" not in topo.siblings_of("inventory")


def test_proxy_selection(topo: Topology) -> None:
    assert topo.default_downstream_proxy("api-gateway") == "gateway_orders"
    assert topo.default_downstream_proxy("orders") == "orders_inventory"
    assert topo.default_downstream_proxy("inventory") == "inventory_redis"
    assert topo.outage_proxy("orders") == "orders_postgres"
    assert topo.outage_proxy("api-gateway") == "gateway_orders"
    assert topo.proxy_for_dependency("orders", "payments") == "orders_payments"
    assert topo.proxy_for_dependency("orders", "redis") is None


def test_container_lookup(topo: Topology) -> None:
    assert topo.container_of("orders") == "argus-orders"
    assert topo.container_of("postgres") == "argus-postgres"
    assert topo.kind_of("orders") == "service"
    assert topo.kind_of("redis") == "infrastructure"
    with pytest.raises(KeyError):
        topo.kind_of("nope")


def test_invalid_topologies_rejected() -> None:
    base = {
        "gateway": "a",
        "toxiproxy_url": "http://t",
        "services": {"a": {"container": "a", "url": "http://a", "admin_url": "http://a:1", "depends_on": ["b"]}},
    }
    with pytest.raises(ValueError, match="unknown node"):
        Topology.model_validate(base)
    cyclic = {
        "gateway": "a",
        "toxiproxy_url": "http://t",
        "services": {
            "a": {"container": "a", "url": "u", "admin_url": "u", "depends_on": ["b"]},
            "b": {"container": "b", "url": "u", "admin_url": "u", "depends_on": ["a"]},
        },
    }
    with pytest.raises(ValueError, match="DAG"):
        _ = Topology.model_validate(cyclic).graph
    with pytest.raises(ValueError, match="unknown proxy"):
        Topology.model_validate(
            {
                "gateway": "a",
                "toxiproxy_url": "u",
                "services": {"a": {"container": "a", "url": "u", "admin_url": "u", "downstream_proxies": {"x": "p"}}},
            }
        )
