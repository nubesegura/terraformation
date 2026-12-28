"""AWS side of the dependency graph: edges inferred from exact ARN values, and context data sources."""

from __future__ import annotations

from functools import partial
from typing import Any

from terraformation.aws_map.loader import ResourceMap, default_map
from terraformation.aws_map.resolver import lambda_matches, normalize_lambda_ref, resolve
from terraformation_core import graph as core
from terraformation_core.graph import NodeKey, cap_nodes
from terraformation_core.masking import MASK
from terraformation_core.models import Graph, ParsedState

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

_Group = tuple[str, str, str]  # (state path, cfn type, identity)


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


def infer_edges(states: list[tuple[str, ParsedState]], rmap: ResourceMap) -> set[tuple[NodeKey, NodeKey]]:
    """Edges from exact ARN values (and normalized Lambda references) to the primary of a map group.

    Never matched by id, name or substring; masked values and a resource's own identity never match.
    """
    if not rmap.usable:
        return set()
    base = {(p, i.address): i.base_address for p, s in states for i in s.instances}
    group_of: dict[NodeKey, _Group] = {}
    by_arn: dict[str, set[tuple[NodeKey, _Group]]] = {}
    functions: list[tuple[NodeKey, dict[str, str], _Group]] = []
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
    found: set[tuple[NodeKey, NodeKey]] = set()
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
                targets: list[tuple[NodeKey, _Group]] = []
                if value.startswith("arn:") and len(by_arn.get(value, ())) == 1:
                    targets += by_arn[value]
                ref = normalize_lambda_ref(value) if key == lambda_attr else None
                if ref is not None:
                    hits = [(t, g) for t, a, g in functions if lambda_matches(ref, a)]
                    if len(hits) == 1:
                        targets.append(hits[0])
                found |= {(source, t) for t, g in targets if t != source and g != sgid}
    return found


def default_edges(states: list[tuple[str, ParsedState]]) -> set[tuple[NodeKey, NodeKey]]:
    """Inferred edges with the map shipped in the package."""
    return infer_edges(states, default_map())


def build_graph(state: ParsedState, rmap: ResourceMap | None = None) -> Graph:
    """Graph of one state: declared dependencies plus edges inferred from exact ARN values."""
    return core.build_graph(state, partial(infer_edges, rmap=rmap or default_map()), CONTEXT_TYPES)


def build_project_graph(
    states: list[tuple[str, ParsedState]], rmap: ResourceMap | None = None, prefixed: bool | None = None
) -> Graph:
    """Joined graph of several states; ids are prefixed with the state path (default: more than one state)."""
    edges_of = partial(infer_edges, rmap=rmap or default_map())
    return core.build_project_graph(states, edges_of, CONTEXT_TYPES, prefixed)


__all__ = ["CONTEXT_TYPES", "build_graph", "build_project_graph", "cap_nodes", "default_edges", "infer_edges"]
