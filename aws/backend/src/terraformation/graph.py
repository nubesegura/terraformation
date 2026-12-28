"""Dependency graph between resources and between modules, with edges inferred from exact ARN values."""

from __future__ import annotations

from typing import Any

from terraformation.aws_map.loader import ResourceMap, default_map
from terraformation.aws_map.resolver import lambda_matches, normalize_lambda_ref, resolve
from terraformation_core.masking import MASK
from terraformation_core.models import Graph, GraphEdge, GraphNode, ModuleEdge, ParsedState
from terraformation_core.parser import strip_instance_keys

# Data sources that only describe the caller's context; the client hides them by default.
CONTEXT_TYPES = frozenset(
    {
        "aws_caller_identity",
        "aws_partition",
        "aws_region",
        "aws_default_tags",
        "aws_availability_zones",
        "aws_session_context",
    }
)

_Key = tuple[str, str]  # (state path, base address)
_Group = tuple[str, str, str]  # (state path, cfn type, identity)


def _module_of(address: str) -> str:
    """Module (without keys) of a resource/module address."""
    parts = strip_instance_keys(address).split(".")
    mod: list[str] = []
    i = 0
    while i + 1 < len(parts) and parts[i] == "module":
        mod += parts[i : i + 2]
        i += 2
    return ".".join(mod) if mod else "root"


def _items(state: ParsedState) -> list[dict[str, Any]]:
    return [
        {
            "address": i.address,
            "type": i.type,
            "module": i.module,
            "provider": i.provider,
            "mode": i.mode,
            "attrs": i.attributes,
        }
        for i in state.instances
    ]


def infer_edges(states: list[tuple[str, ParsedState]], rmap: ResourceMap) -> set[tuple[_Key, _Key]]:
    """Edges from exact ARN values (and normalized Lambda references) to the primary of a map group.

    Never matched by id, name or substring; masked values and a resource's own identity never match.
    """
    if not rmap.usable:
        return set()
    base = {(p, i.address): i.base_address for p, s in states for i in s.instances}
    group_of: dict[_Key, _Group] = {}
    by_arn: dict[str, set[tuple[_Key, _Group]]] = {}
    functions: list[tuple[_Key, dict[str, str], _Group]] = []
    attrs_of = {(p, i.address): i.attributes for p, s in states for i in s.instances}
    for path, state in states:
        for g in resolve(_items(state), rmap).groups:
            gid = (path, g.cfn_type, g.identity)
            for c in (*g.primaries, *g.components):
                group_of[(path, c.address)] = gid
            first = g.primaries[0]
            target = (path, base[(path, first.address)])
            if g.identity.startswith("arn:"):
                by_arn.setdefault(g.identity, set()).add((target, gid))
            for c in g.primaries:
                if c.tf_type == "aws_lambda_function":
                    functions.append(((path, base[(path, c.address)]), attrs_of[(path, c.address)], gid))
    found: set[tuple[_Key, _Key]] = set()
    for path, state in states:
        for inst in state.instances:
            if inst.mode != "managed":
                continue
            entry = rmap.entries.get(inst.type)
            own = {"id", "arn", *(entry.identity if entry else ())}
            lambda_attr = entry.parent.child_attr if entry and entry.parent and entry.parent.match else None
            source = (path, inst.base_address)
            sgid = group_of.get((path, inst.address))
            for key, value in inst.attributes.items():
                if key in own or not value or value == MASK:
                    continue
                targets: list[tuple[_Key, _Group]] = []
                if value.startswith("arn:") and len(by_arn.get(value, ())) == 1:
                    targets += by_arn[value]
                ref = normalize_lambda_ref(value) if key == lambda_attr else None
                if ref is not None:
                    hits = [(t, g) for t, a, g in functions if lambda_matches(ref, a)]
                    if len(hits) == 1:
                        targets.append(hits[0])
                found |= {(source, t) for t, g in targets if t != source and g != sgid}
    return found


def _assemble(states: list[tuple[str, ParsedState]], rmap: ResourceMap, prefixed: bool) -> Graph:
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
                context=inst.mode == "data" and inst.type in CONTEXT_TYPES,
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
        (nid(*s), nid(*t), s[0] != t[0])
        for s, t in infer_edges(states, rmap)
        if (nid(*s), nid(*t)) not in declared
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


def build_graph(state: ParsedState, rmap: ResourceMap | None = None) -> Graph:
    """Graph of one state: declared dependencies plus edges inferred from exact ARN values."""
    return _assemble([("", state)], rmap or default_map(), prefixed=False)


def build_project_graph(
    states: list[tuple[str, ParsedState]], rmap: ResourceMap | None = None, prefixed: bool | None = None
) -> Graph:
    """Joined graph of several states; ids are prefixed with the state path (default: more than one state)."""
    return _assemble(
        states, rmap or default_map(), prefixed=len(states) > 1 if prefixed is None else prefixed
    )


def cap_nodes(graph: Graph, limit: int) -> Graph:
    """Keeps at most ``limit`` nodes (non-context first) and the edges between them."""
    keep = {n.id for n in sorted(graph.nodes, key=lambda n: (n.context, n.id))[:limit]}
    return Graph(
        nodes=[n for n in graph.nodes if n.id in keep],
        edges=[e for e in graph.edges if e.source in keep and e.target in keep],
        module_edges=graph.module_edges,
    )
