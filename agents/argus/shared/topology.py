from functools import cached_property
from pathlib import Path
from typing import Literal

import networkx as nx
import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ServiceNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    container: str
    url: str
    admin_url: str
    depends_on: list[str] = Field(default_factory=list)
    downstream_proxies: dict[str, str] = Field(default_factory=dict)
    datastore_proxy: str | None = None


class InfraNode(BaseModel):
    model_config = ConfigDict(extra="forbid")

    container: str


class ProxySpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    listen: str
    upstream: str


NodeKind = Literal["service", "infrastructure"]


class Topology(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    gateway: str
    toxiproxy_url: str
    services: dict[str, ServiceNode]
    infrastructure: dict[str, InfraNode] = Field(default_factory=dict)
    banned: list[str] = Field(default_factory=list)
    proxies: dict[str, ProxySpec] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _check_references(self) -> "Topology":
        known = set(self.services) | set(self.infrastructure)
        for name, node in self.services.items():
            for dep in node.depends_on:
                if dep not in known:
                    msg = f"service {name} depends on unknown node {dep}"
                    raise ValueError(msg)
            for proxy in node.downstream_proxies.values():
                if proxy not in self.proxies:
                    msg = f"service {name} references unknown proxy {proxy}"
                    raise ValueError(msg)
            if node.datastore_proxy and node.datastore_proxy not in self.proxies:
                msg = f"service {name} datastore proxy {node.datastore_proxy} is unknown"
                raise ValueError(msg)
        if self.gateway not in self.services:
            msg = f"gateway {self.gateway} is not a service"
            raise ValueError(msg)
        for name in self.banned:
            if name not in known:
                msg = f"banned node {name} is unknown"
                raise ValueError(msg)
        return self

    @classmethod
    def load(cls, path: Path) -> "Topology":
        with path.open("r", encoding="utf-8") as handle:
            raw = yaml.safe_load(handle)
        return cls.model_validate(raw)

    @cached_property
    def graph(self) -> "nx.DiGraph[str]":
        graph: nx.DiGraph[str] = nx.DiGraph()
        for name in self.services:
            graph.add_node(name, kind="service")
        for name, node in self.services.items():
            for dep in node.depends_on:
                if dep not in graph:
                    graph.add_node(dep, kind="infrastructure")
                graph.add_edge(name, dep)
        if not nx.is_directed_acyclic_graph(graph):
            msg = "topology must be a DAG"
            raise ValueError(msg)
        return graph

    @property
    def service_names(self) -> list[str]:
        return list(self.services)

    @property
    def node_count(self) -> int:
        return int(self.graph.number_of_nodes())

    def kind_of(self, name: str) -> NodeKind:
        if name in self.services:
            return "service"
        if name in self.infrastructure:
            return "infrastructure"
        msg = f"unknown node {name}"
        raise KeyError(msg)

    def is_banned(self, name: str) -> bool:
        return name in self.banned

    def container_of(self, name: str) -> str:
        if name in self.services:
            return self.services[name].container
        return self.infrastructure[name].container

    def callers_of(self, name: str) -> set[str]:
        return set(nx.ancestors(self.graph, name))

    def direct_callers_of(self, name: str) -> set[str]:
        return set(self.graph.predecessors(name))

    def dependencies_of(self, name: str) -> set[str]:
        return set(nx.descendants(self.graph, name))

    def direct_dependencies_of(self, name: str) -> set[str]:
        return set(self.graph.successors(name))

    def siblings_of(self, name: str) -> set[str]:
        siblings: set[str] = set()
        for caller in self.direct_callers_of(name):
            siblings |= self.direct_dependencies_of(caller)
        for dep in self.direct_dependencies_of(name):
            siblings |= self.direct_callers_of(dep)
        siblings.discard(name)
        return siblings

    def impacted_by(self, name: str) -> set[str]:
        return {name} | self.callers_of(name)

    def blast_radius(self, name: str) -> float:
        return len(self.impacted_by(name)) / self.node_count

    def neighbourhood(self, name: str) -> set[str]:
        return {name} | self.direct_callers_of(name) | self.direct_dependencies_of(name)

    def proxy_for_dependency(self, service: str, dependency: str) -> str | None:
        return self.services[service].downstream_proxies.get(dependency)

    def default_downstream_proxy(self, service: str) -> str | None:
        node = self.services[service]
        for dep in node.depends_on:
            if dep in self.services and dep in node.downstream_proxies:
                return node.downstream_proxies[dep]
        return node.datastore_proxy

    def outage_proxy(self, service: str) -> str | None:
        node = self.services[service]
        if node.datastore_proxy:
            return node.datastore_proxy
        return self.default_downstream_proxy(service)
