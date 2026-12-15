"""Versioned topology loader (stdlib tomllib; no new runtime dependencies)."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

TOPOLOGY_DIR = Path(__file__).parent / "topologies"


class TopologyError(ValueError):
    pass


@dataclass(frozen=True)
class ServiceSpec:
    key: str
    name: str
    baseline_latency_seconds: float


@dataclass(frozen=True)
class Edge:
    caller: str
    callee: str
    operation: str
    position: int


@dataclass(frozen=True)
class Topology:
    version: str
    scrape_interval_seconds: int
    client_timeout_seconds: float
    services: dict[str, ServiceSpec]
    edges: tuple[Edge, ...]

    def edges_from(self, caller: str) -> tuple[Edge, ...]:
        return tuple(sorted((e for e in self.edges if e.caller == caller), key=lambda e: e.position))

    def name_of(self, key: str) -> str:
        return self.services[key].name


def parse_topology(data: dict) -> Topology:
    try:
        services = {
            key: ServiceSpec(key, spec["name"], float(spec["baseline_latency_seconds"]))
            for key, spec in data["services"].items()
        }
        edges = tuple(
            Edge(e["caller"], e["callee"], e["operation"], int(e["position"]))
            for e in data.get("edges", [])
        )
        topology = Topology(
            version=data["version"],
            scrape_interval_seconds=int(data["scrape_interval_seconds"]),
            client_timeout_seconds=float(data["client_timeout_seconds"]),
            services=services,
            edges=edges,
        )
    except KeyError as error:
        raise TopologyError(f"topology is missing field {error}") from error
    for edge in edges:
        for end in (edge.caller, edge.callee):
            if end not in services:
                raise TopologyError(f"edge references unknown service {end!r}")
    seen: set[tuple[str, int]] = set()
    for edge in edges:
        key = (edge.caller, edge.position)
        if key in seen:
            raise TopologyError(f"duplicate call position {edge.position} for {edge.caller!r}")
        seen.add(key)
    if topology.scrape_interval_seconds < 1:
        raise TopologyError("scrape_interval_seconds must be >= 1")
    return topology


def load_topology(name_or_path: str | Path = "self_healing_demo.v1") -> Topology:
    path = Path(name_or_path)
    if path.suffix != ".toml":
        path = TOPOLOGY_DIR / f"{name_or_path}.toml"
    with open(path, "rb") as handle:
        return parse_topology(tomllib.load(handle))
