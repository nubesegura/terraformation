"""Groups the instances of a state into AWS resources. Fails safe: anything doubtful goes to "unmapped".

Rules:
* Never matched by name or similarity: only by the map's explicit rules.
* Every managed resource ends up in exactly one group: AWS resource, unmapped, helper or data.
* If the map is unavailable, no managed resource is considered mapped.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from terraformation.aws_map.loader import MapEntry, ResourceMap
from terraformation_core.masking import MASK

# Providers that do not create AWS infrastructure (utilities). Listed separately, not hidden.
HELPER_PROVIDERS = frozenset(
    {"random", "time", "null", "local", "tls", "archive", "external", "template", "http", "cloudinit"}
)

# Reasons for "unmapped"
NO_RULE = "no_rule"
NON_AWS_PROVIDER = "non_aws_provider"
MISSING_IDENTITY = "missing_identity"
MISSING_PARENT_REF = "missing_parent_ref"
ORPHAN_CHILD = "orphan_child"
AMBIGUOUS_PARENT = "ambiguous_parent"
INVALID_ENTRY = "invalid_map_entry"
MAP_UNAVAILABLE = "map_unavailable"

MAX_CHAIN_DEPTH = 5

_FN_NAME = r"[A-Za-z0-9_-]{1,140}"
_QUALIFIER = r"(?:\$LATEST|[A-Za-z0-9_-]{1,128})"
_ACCOUNT = r"\d{12}"
_LAMBDA_REF_RE = re.compile(
    rf"^(?:arn:aws[a-z-]*:lambda:(?P<region>[a-z0-9-]+):(?P<acct>{_ACCOUNT}):function:"
    rf"|(?P<acct2>{_ACCOUNT}):function:)?"
    rf"(?!function:)(?P<name>{_FN_NAME})(?::{_QUALIFIER})?$"
)


@dataclass
class Component:
    address: str
    tf_type: str
    cfn_type: str | None = None


@dataclass
class AwsGroup:
    cfn_type: str
    identity: str
    name: str
    status: str  # verified | provisional
    primaries: list[Component] = field(default_factory=list)
    components: list[Component] = field(default_factory=list)


@dataclass
class Unmapped:
    address: str
    tf_type: str
    reason: str
    detail: str = ""
    module: str = "root"


@dataclass
class Linked:
    """A child whose parent lives in exactly one other state of the project."""

    address: str
    tf_type: str
    module: str
    cfn_type: str | None
    target_state_path: str
    target_identity: str
    target_name: str


@dataclass
class Resolution:
    groups: list[AwsGroup] = field(default_factory=list)
    linked: list[Linked] = field(default_factory=list)
    unmapped: list[Unmapped] = field(default_factory=list)
    helpers: list[Component] = field(default_factory=list)
    data: list[Component] = field(default_factory=list)

    def coverage(self) -> dict[str, Any]:
        mapped = sum(len(g.primaries) + len(g.components) for g in self.groups)
        total = mapped + len(self.linked) + len(self.unmapped)
        by_reason: dict[str, int] = defaultdict(int)
        for u in self.unmapped:
            by_reason[u.reason] += 1
        return {
            "managed_total": total,
            "mapped": mapped,
            "linked": len(self.linked),
            "unmapped": len(self.unmapped),
            "percent": round(100 * (mapped + len(self.linked)) / total, 1) if total else 100.0,
            "unmapped_by_reason": dict(sorted(by_reason.items())),
            "aws_resources": len(self.groups),
        }


def provider_short(provider: str) -> str:
    """``registry.terraform.io/hashicorp/aws`` / ``provider["..."]`` / ``provider.aws`` -> ``aws``."""
    text = (
        provider.strip().strip('"[]').replace("provider", "", 1)
        if provider.startswith("provider")
        else provider
    )
    text = text.strip('."[] ')
    return text.rsplit("/", 1)[-1].split(".")[0].split('"')[0] if text else ""


def normalize_lambda_ref(value: str) -> tuple[str, str | None, str | None] | None:
    """Lambda reference -> (function name, account or None, region or None); None if not a known form."""
    m = _LAMBDA_REF_RE.match(value)
    if m is None:
        return None
    return m["name"], m["acct"] or m["acct2"], m["region"]


def lambda_matches(ref: tuple[str, str | None, str | None], attrs: dict[str, str]) -> bool:
    """The function has the reference's name and, when the reference states them, account and region."""
    name, account, region = ref
    if _usable(attrs.get("function_name")) != name:
        return False
    if account is None and region is None:
        return True
    arn = _usable(attrs.get("arn"))
    parsed = _LAMBDA_REF_RE.match(arn) if arn else None
    if parsed is None or parsed["region"] is None or parsed["name"] != name:
        return False
    return account in (None, parsed["acct"]) and region in (None, parsed["region"])


def _usable(value: Any) -> str | None:
    if isinstance(value, str) and value and value != MASK:
        return value
    return None


def _first(attrs: dict[str, str], keys: tuple[str, ...]) -> str | None:
    for k in keys:
        v = _usable(attrs.get(k))
        if v is not None:
            return v
    return None


def _display_name(entry: MapEntry, attrs: dict[str, str], identity: str) -> str:
    name = _first(attrs, entry.name)
    if name:
        return name
    return identity.rsplit("/", 1)[-1].rsplit(":", 1)[-1] or identity


@dataclass
class _Node:
    item: dict[str, Any]
    entry: MapEntry


def _unmapped(item: dict[str, Any], reason: str, detail: str = "") -> Unmapped:
    return Unmapped(item.get("address", ""), item.get("type", ""), reason, detail, item.get("module", "root"))


# Terraform type -> [(attributes, root group)] of the already resolved resources
_Registry = dict[str, list[tuple[dict[str, str], AwsGroup]]]


def _find_parent_group(node: _Node, registry: _Registry) -> tuple[AwsGroup | None, str]:
    """Root group of the parent. ``(None, "")`` = not resolved yet; ``(None, reason)`` = final."""
    rule = node.entry.parent
    assert rule is not None
    value = _usable((node.item.get("attrs") or {}).get(rule.child_attr))
    if value is None:
        return None, MISSING_PARENT_REF
    ref = normalize_lambda_ref(value) if rule.match == "lambda_ref" else None
    if rule.match == "lambda_ref" and ref is None:
        return None, MISSING_PARENT_REF
    matches: dict[int, AwsGroup] = {}
    for attrs, group in registry.get(rule.type, []):
        hit = (
            lambda_matches(ref, attrs)
            if ref is not None
            else any(_usable(attrs.get(a)) == value for a in rule.parent_attr)
        )
        if hit:
            matches[id(group)] = group
    if len(matches) > 1:
        return None, AMBIGUOUS_PARENT
    if matches:
        return next(iter(matches.values())), ""
    return None, ""


def _resolve_children(out: Resolution, children: list[_Node], registry: _Registry) -> list[_Node]:
    """Attaches children to their groups; returns those whose parent was not found in this state."""
    pending = children
    for _ in range(MAX_CHAIN_DEPTH):
        still: list[_Node] = []
        for node in pending:
            group, reason = _find_parent_group(node, registry)
            if reason:
                detail = (
                    "the link attribute has no usable value or reference form"
                    if reason == MISSING_PARENT_REF
                    else "the parent matches more than one resource"
                )
                out.unmapped.append(_unmapped(node.item, reason, detail))
            elif group is None:
                still.append(node)
            else:
                tf_type = node.item.get("type", "")
                group.components.append(Component(node.item.get("address", ""), tf_type, node.entry.cfn_type))
                if node.entry.status == "provisional":
                    group.status = "provisional"
                registry.setdefault(tf_type, []).append((node.item.get("attrs") or {}, group))
        if len(still) == len(pending):
            pending = still
            break
        pending = still
    return pending


def _states(n: int) -> str:
    return "state" if n == 1 else "states"


def _link_orphans(
    out: Resolution,
    orphans: list[_Node],
    others: Mapping[str, list[dict[str, Any]]],
    rmap: ResourceMap,
    states_total: int,
) -> None:
    """Looks for each orphan's parent in the other states; exactly one match links it, never a guess."""
    registries = {path: _resolve_state(items, rmap)[1] for path, items in sorted(others.items())}
    checked = len(registries)
    scope = (
        f"{checked} other {_states(checked)} checked"
        if states_total <= checked
        else f"checked {checked} of {states_total} states"
    )
    for node in orphans:
        rule = node.entry.parent
        assert rule is not None
        found: list[tuple[str, AwsGroup]] = []
        ambiguous = False
        for path, registry in registries.items():
            group, reason = _find_parent_group(node, registry)
            ambiguous = ambiguous or bool(reason)
            if group is not None:
                found.append((path, group))
        item = node.item
        if ambiguous or len(found) > 1:
            n = len({path for path, _ in found})
            out.unmapped.append(
                _unmapped(
                    item,
                    AMBIGUOUS_PARENT,
                    f"the parent ({rule.type}) matches resources in {max(n, 1)} other {_states(max(n, 1))}",
                )
            )
        elif found:
            path, group = found[0]
            out.linked.append(
                Linked(
                    item.get("address", ""),
                    item.get("type", ""),
                    item.get("module", "root"),
                    node.entry.cfn_type,
                    path,
                    group.identity,
                    group.name,
                )
            )
        else:
            out.unmapped.append(
                _unmapped(item, ORPHAN_CHILD, f"parent ({rule.type}) not found in this state nor in {scope}")
            )


def resolve(
    items: list[dict[str, Any]],
    rmap: ResourceMap,
    other_states: Mapping[str, list[dict[str, Any]]] | None = None,
    states_total: int | None = None,
) -> Resolution:
    """``items``: RES# items (address, type, name, module, provider, mode, attrs).

    ``other_states``: items of the other current states of the project, keyed by state path, supplied by the
    caller (no I/O here); ``states_total``: how many other states exist when only some were supplied.
    """
    out, _, orphans = _resolve_state(items, rmap)
    if other_states is None:
        for node in orphans:
            parent_type = node.entry.parent.type if node.entry.parent else "?"
            out.unmapped.append(
                _unmapped(node.item, ORPHAN_CHILD, f"parent ({parent_type}) not found in this state")
            )
    else:
        _link_orphans(out, orphans, other_states, rmap, max(states_total or 0, len(other_states)))
    out.linked.sort(key=lambda link: link.address)
    out.unmapped.sort(key=lambda u: (u.reason, u.address))
    return out


def _resolve_state(
    items: list[dict[str, Any]], rmap: ResourceMap
) -> tuple[Resolution, _Registry, list[_Node]]:
    out = Resolution()
    groups: dict[tuple[str, str], AwsGroup] = {}
    registry: _Registry = {}
    children: list[_Node] = []

    for item in sorted(items, key=lambda i: i.get("address", "")):
        comp = Component(item.get("address", ""), item.get("type", ""))
        if item.get("mode") == "data":
            out.data.append(comp)
            continue
        provider = provider_short(item.get("provider", ""))
        if provider in HELPER_PROVIDERS:
            out.helpers.append(comp)
            continue
        if provider != "aws":
            out.unmapped.append(_unmapped(item, NON_AWS_PROVIDER, provider or "proveedor desconocido"))
            continue
        if not rmap.usable:
            out.unmapped.append(_unmapped(item, MAP_UNAVAILABLE, "the map could not be loaded"))
            continue
        tf_type = item.get("type", "")
        if tf_type in rmap.invalid:
            out.unmapped.append(_unmapped(item, INVALID_ENTRY, rmap.invalid[tf_type]))
            continue
        entry = rmap.entries.get(tf_type)
        if entry is None:
            out.unmapped.append(_unmapped(item, NO_RULE, "type has no rule in the map"))
            continue
        attrs = item.get("attrs") or {}
        if entry.role == "child":
            children.append(_Node(item, entry))
            continue
        identity = _first(attrs, entry.identity)
        if identity is None or entry.cfn_type is None:
            out.unmapped.append(
                _unmapped(item, MISSING_IDENTITY, f"no usable value in {', '.join(entry.identity)}")
            )
            continue
        key = (entry.cfn_type, identity)
        group = groups.get(key)
        if group is None:
            group = AwsGroup(entry.cfn_type, identity, _display_name(entry, attrs, identity), entry.status)
            groups[key] = group
        elif entry.status == "provisional":
            group.status = "provisional"
        group.primaries.append(Component(comp.address, tf_type, entry.cfn_type))
        registry.setdefault(tf_type, []).append((attrs, group))

    orphans = _resolve_children(out, children, registry)
    out.groups = sorted(groups.values(), key=lambda g: (g.cfn_type, g.name, g.identity))
    for g in out.groups:
        g.components.sort(key=lambda c: c.address)
    return out, registry, orphans
