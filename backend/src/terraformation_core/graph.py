"""Dependency graph between resources and between modules.

Edges inferred from cloud identifiers and the data sources hidden as context are given by the edition.
"""

from __future__ import annotations

from collections.abc import Callable

from terraformation_core.models import Graph, GraphEdge, GraphNode, ModuleEdge, ParsedState
from terraformation_core.parser import strip_instance_keys

NodeKey = tuple[str, str]  # (state path, base address)
EdgeInference = Callable[[list[tuple[str, ParsedState]]], set[tuple[NodeKey, NodeKey]]]


def _module_of(address: str) -> str:
    """Module (without keys) of a resource/module address."""
    parts = strip_instance_keys(address).split(".")
    mod: list[str] = []
    i = 0
    while i + 1 < len(parts) and parts[i] == "module":
        mod += parts[i : i + 2]
        i += 2
    return ".".join(mod) if mod else "root"


def _assemble(
    states: list[tuple[str, ParsedState]],
    edges_of: EdgeInference,
    context_types: frozenset[str],
    prefixed: bool,
) -> Graph:
    def nid(path: str, address: str) -> str:
        return f"{path}::{address}" if prefixed else address

    nodes: dict[str, GraphNode] = {}
    declared: set[tuple[str, str]] = set()
    for path, state in states:
        local: dict[str, GraphNode] = {}
        for inst in state.instances:
            node = local.get(inst.base_address)
            if node:
                node.instances += 1
                continue
            local[inst.base_address] = GraphNode(
                id=nid(path, inst.base_address),
                kind="data" if inst.mode == "data" else "resource",
                type=inst.type,
                name=inst.name,
                module=inst.module_base,
                provider=inst.provider,
                context=inst.mode == "data" and inst.type in context_types,
                state_path=path,
            )
        for inst in state.instances:
            for dep in inst.dependencies:
                target = strip_instance_keys(dep)
                if target not in local:
                    if not target.startswith("module."):
                        continue  # reference to something that is not in the state
                    local[target] = GraphNode(
                        id=nid(path, target),
                        kind="module",
                        name=target,
                        module=_module_of(target),
                        state_path=path,
                    )
                if target != inst.base_address:
                    declared.add((nid(path, inst.base_address), nid(path, target)))
        nodes |= {n.id: n for n in local.values()}
    edges = [GraphEdge(source=s, target=t) for s, t in sorted(declared)]
    inferred = sorted(
        (nid(*s), nid(*t), s[0] != t[0]) for s, t in edges_of(states) if (nid(*s), nid(*t)) not in declared
    )
    edges += [GraphEdge(source=s, target=t, kind="cross_state" if x else "inferred") for s, t, x in inferred]
    module_counts: dict[tuple[str, str], int] = {}
    for e in edges:
        dst = nodes[e.target]
        a, b = nodes[e.source].module, dst.name if dst.kind == "module" else dst.module
        if a != b and e.kind == "declared":
            module_counts[(a, b)] = module_counts.get((a, b), 0) + 1
    return Graph(
        nodes=sorted(nodes.values(), key=lambda n: n.id),
        edges=edges,
        module_edges=[ModuleEdge(source=s, target=t, count=c) for (s, t), c in sorted(module_counts.items())],
    )


def build_graph(state: ParsedState, edges_of: EdgeInference, context_types: frozenset[str]) -> Graph:
    """Graph of one state: declared dependencies plus the inferred edges."""
    return _assemble([("", state)], edges_of, context_types, prefixed=False)


def build_project_graph(
    states: list[tuple[str, ParsedState]],
    edges_of: EdgeInference,
    context_types: frozenset[str],
    prefixed: bool | None = None,
) -> Graph:
    """Joined graph of several states; ids are prefixed with the state path (default: more than one state)."""
    return _assemble(
        states, edges_of, context_types, prefixed=len(states) > 1 if prefixed is None else prefixed
    )


def cap_nodes(graph: Graph, limit: int) -> Graph:
    """Keeps at most ``limit`` nodes (non-context first) and the edges between them."""
    keep = {n.id for n in sorted(graph.nodes, key=lambda n: (n.context, n.id))[:limit]}
    return Graph(
        nodes=[n for n in graph.nodes if n.id in keep],
        edges=[e for e in graph.edges if e.source in keep and e.target in keep],
        module_edges=graph.module_edges,
    )
