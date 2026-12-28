"""Common read routes. The edition registers them, with its own routes in between.

``default_path`` is the path of the state a request refers to when it names none.
"""

from __future__ import annotations

import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from terraformation_core.api.schemas import (
    ActiveLock,
    ActiveLocks,
    Dashboard,
    DayActivity,
    Facets,
    LockHistory,
    LockRecord,
    ModuleOut,
    ProjectGraph,
    ProjectList,
    ProjectOut,
    SearchHit,
    SearchResult,
    SkippedState,
    StateDetail,
    StateInfoOut,
    Timeline,
    TimelineEvent,
    VersionList,
    VersionOut,
)
from terraformation_core.api.services import (
    BUILD_RESERVE_S,
    TIME_BUDGET_S,
    Services,
    decode_cursor,
    encode_cursor,
    parse_ts,
)
from terraformation_core.diff import diff_states
from terraformation_core.graph import build_graph, build_project_graph, cap_nodes
from terraformation_core.models import Graph, StateDiff, StateInfo
from terraformation_core.names import StateRef
from terraformation_core.parser import strip_instance_keys

_services: Services | None = None


def set_services(svc: Services | None) -> None:
    global _services
    _services = svc


def get_services() -> Services:
    if _services is None:  # pragma: no cover - configured in the handler
        raise RuntimeError("servicios no inicializados")
    return _services


MAX_PROJECT_NODES = 600  # same limit as the web client

Svc = Annotated[Services, Depends(get_services)]
Workspace = Annotated[str, Query(description="Workspace de Terraform")]
StatePath = Annotated[
    str,
    Query(
        description="Path of the state inside the project (includes the file, e.g. `network/prod.tfstate`)"
    ),
]
Limit = Annotated[int, Query(ge=1, le=500)]


def _top(counter: Counter[str], n: int) -> dict[str, int]:
    return dict(counter.most_common(n))


def project_out(svc: Services, s: dict[str, Any], activity: list[int] | None = None) -> ProjectOut:
    return ProjectOut(
        project=s.get("project", ""),
        workspace=s.get("workspace", "default"),
        path=s.get("path", svc.default_path),
        last_modified=s.get("last_modified"),
        serial=s.get("serial"),
        terraform_version=s.get("terraform_version"),
        lineage=s.get("lineage"),
        resource_count=int(s.get("resource_count", 0)),
        version_count=int(s.get("version_count", 0)),
        current_version_id=s.get("current_version_id"),
        deleted=bool(s.get("deleted", False)),
        lock=svc.lock_out(s),
        activity=activity or [],
        by_type=s.get("by_type", {}),
        by_provider=s.get("by_provider", {}),
        by_module=s.get("by_module", {}),
    )


def _version_out(item: dict[str, Any], current: str | None) -> VersionOut:
    return VersionOut(
        version_id=item["version_id"],
        last_modified=item["last_modified"],
        kind=item.get("kind", "state"),
        serial=int(item.get("serial", 0)),
        lineage=item.get("lineage", ""),
        terraform_version=item.get("terraform_version", ""),
        resource_count=int(item.get("resource_count", 0)),
        size=int(item.get("size", 0)),
        added=int(item.get("added", 0)),
        removed=int(item.get("removed", 0)),
        modified=int(item.get("modified", 0)),
        parse_error=item.get("parse_error"),
        is_current=item["version_id"] == current,
    )


def diff_versions(svc: Services, ref: StateRef, from_version: str, to_version: str) -> StateDiff:
    a, b = svc.version_item(ref, from_version), svc.version_item(ref, to_version)
    old, new = svc.load_state(a), svc.load_state(b)
    return diff_states(
        old,
        new,
        StateInfo(version_id=a["version_id"], last_modified=a["last_modified"]),
        StateInfo(version_id=b["version_id"], last_modified=b["last_modified"]),
    )


def _active_locks(svc: Services) -> list[ActiveLock]:
    out = []
    for s in svc.store.locked_summaries():
        lock = svc.lock_out(s)
        out.append(
            ActiveLock(
                project=s["project"],
                workspace=s["workspace"],
                path=s.get("path", svc.default_path),
                **lock.model_dump(),
            )
        )
    out.sort(key=lambda a: a.since or "")
    return out


def register_history_routes(router: APIRouter, default_path: str) -> None:
    """Projects, versions, timeline, state detail and diff."""

    @router.get("/projects", response_model=ProjectList, tags=["projects"], summary="Overview de proyectos")
    def list_projects(
        svc: Svc,
        q: str | None = None,
        limit: Limit = 200,
        activity: bool = True,
    ) -> ProjectList:
        """Projects (state = project + workspace) ordered by last modification."""
        items = svc.summaries()
        if q:
            items = [
                i
                for i in items
                if q.lower() in f"{i.get('project', '')}/{i.get('workspace', '')}/{i.get('path', '')}".lower()
            ]
        items = items[:limit]
        acts: list[list[int]] = [[] for _ in items]
        if activity and items:
            with ThreadPoolExecutor(max_workers=8) as pool:
                acts = list(
                    pool.map(
                        lambda i: svc.activity(
                            StateRef(i["project"], i["workspace"], i.get("path", default_path))
                        ),
                        items,
                    )
                )
        return ProjectList(items=[project_out(svc, i, a) for i, a in zip(items, acts, strict=True)])

    @router.get(
        "/projects/{project}", response_model=ProjectOut, tags=["projects"], summary="Detalle de proyecto"
    )
    def get_project(
        project: str, svc: Svc, workspace: Workspace = "default", path: StatePath = default_path
    ) -> ProjectOut:
        ref = StateRef(project, workspace, path)
        s = svc.summary(ref)
        cur = svc.store.get_lock_current(ref)
        out = project_out(svc, s, svc.activity(ref))
        out.lock = svc.lock_out(s, cur)
        return out

    @router.get(
        "/projects/{project}/versions",
        response_model=VersionList,
        tags=["projects"],
        summary="Versions of a state",
    )
    def list_versions(
        project: str,
        svc: Svc,
        workspace: Workspace = "default",
        path: StatePath = default_path,
        limit: Limit = 100,
    ) -> VersionList:
        ref = StateRef(project, workspace, path)
        current = svc.summary(ref).get("current_version_id")
        versions = svc.store.list_versions(ref)[::-1]
        return VersionList(items=[_version_out(v, current) for v in versions[:limit]])

    @router.get(
        "/projects/{project}/timeline", response_model=Timeline, tags=["projects"], summary="Timeline"
    )
    def timeline(
        project: str,
        svc: Svc,
        workspace: Workspace = "default",
        path: StatePath = default_path,
        limit: Limit = 200,
    ) -> Timeline:
        """Versions with change counts and lock/unlock marks, newest first."""
        ref = StateRef(project, workspace, path)
        events: list[TimelineEvent] = []
        for v in svc.store.list_versions(ref):
            events.append(
                TimelineEvent(
                    type="delete_marker" if v.get("kind") == "delete_marker" else "version",
                    timestamp=v["last_modified"],
                    version_id=v["version_id"],
                    serial=int(v.get("serial", 0)),
                    terraform_version=v.get("terraform_version", ""),
                    resource_count=int(v.get("resource_count", 0)),
                    added=int(v.get("added", 0)),
                    removed=int(v.get("removed", 0)),
                    modified=int(v.get("modified", 0)),
                )
            )
        for lk in svc.store.list_locks(ref):
            events.append(
                TimelineEvent(
                    type="lock_acquired",
                    timestamp=lk.get("acquired_s3") or lk.get("acquired_at", ""),
                    who=lk.get("who"),
                    operation=lk.get("operation"),
                    lock_id=lk.get("lock_id"),
                )
            )
            if lk.get("released_at"):
                events.append(
                    TimelineEvent(
                        type="lock_released",
                        timestamp=lk["released_at"],
                        who=lk.get("who"),
                        operation=lk.get("operation"),
                        lock_id=lk.get("lock_id"),
                        duration_s=lk.get("duration_s"),
                    )
                )
        events.sort(key=lambda e: e.timestamp, reverse=True)
        return Timeline(items=events[:limit])

    @router.get(
        "/projects/{project}/versions/{version_id}",
        response_model=StateDetail,
        tags=["states"],
        summary="State detail at a version",
    )
    def get_state(
        project: str,
        version_id: str,
        svc: Svc,
        workspace: Workspace = "default",
        path: StatePath = default_path,
    ) -> StateDetail:
        """Read from S3 by ``versionId`` and masked in memory. ``current`` = current version."""
        ref = StateRef(project, workspace, path)
        item = svc.version_item(ref, version_id)
        state = svc.load_state(item)
        mods = Counter(i.module for i in state.instances)
        return StateDetail(
            info=StateInfoOut(
                project=project,
                workspace=workspace,
                path=path,
                version_id=item["version_id"],
                last_modified=item["last_modified"],
                terraform_version=state.terraform_version,
                serial=state.serial,
                lineage=state.lineage,
                resource_count=len(state.instances),
                s3_bucket=item.get("bucket", ""),
                s3_key=item.get("key", ""),
            ),
            outputs=state.outputs,
            modules=[ModuleOut(path=p, resource_count=c) for p, c in sorted(mods.items())],
            resources=state.instances,
        )

    @router.get(
        "/projects/{project}/diff",
        response_model=StateDiff,
        response_model_by_alias=True,
        tags=["states"],
        summary="Diff between two versions",
    )
    def diff(
        project: str,
        svc: Svc,
        from_version: Annotated[str, Query(description="versionId origen")],
        to_version: Annotated[str, Query(description="versionId destino (o `current`)")] = "current",
        workspace: Workspace = "default",
        path: StatePath = default_path,
    ) -> StateDiff:
        return diff_versions(svc, StateRef(project, workspace, path), from_version, to_version)


def register_graph_and_lock_routes(router: APIRouter, default_path: str) -> None:
    """State graph, project graph and lock history of a project."""

    @router.get(
        "/projects/{project}/graph", response_model=Graph, tags=["states"], summary="Grafo de dependencias"
    )
    def graph(
        project: str,
        svc: Svc,
        workspace: Workspace = "default",
        path: StatePath = default_path,
        version: str = "current",
    ) -> Graph:
        state = svc.load_state(svc.version_item(StateRef(project, workspace, path), version))
        return build_graph(state, svc.edges_of, svc.context_types)

    @router.get(
        "/projects/{project}/project-graph",
        response_model=ProjectGraph,
        tags=["states"],
        summary="Joined graph of the current states of a project",
    )
    def project_graph(
        project: str,
        svc: Svc,
        workspace: Workspace = "default",
        max_states: Annotated[int, Query(ge=1, le=50)] = 20,
    ) -> ProjectGraph:
        """Nodes of every current state (ids prefixed with the state path) and edges across states."""
        ref = StateRef(project, workspace)
        deadline = time.monotonic() + TIME_BUDGET_S
        states, total, skipped = svc.project_graph_states(ref, max_states, deadline - BUILD_RESERVE_S)
        if not states and not skipped:
            raise HTTPException(404, f"project not found: {project} ({workspace})")
        if time.monotonic() > deadline:
            raise HTTPException(504, "the time budget ran out before the graph could be built")
        prefixed = len(states) + len(skipped) > 1
        full = build_project_graph(states, svc.edges_of, svc.context_types, prefixed)
        g = cap_nodes(full, MAX_PROJECT_NODES) if len(full.nodes) > MAX_PROJECT_NODES else full
        return ProjectGraph(
            **g.model_dump(),
            truncated=g is not full,
            nodes_total=len(full.nodes),
            states_total=total,
            states_included=len(states),
            states_skipped=[SkippedState(path=p, reason=r) for p, r in sorted(skipped.items())],
        )

    @router.get(
        "/projects/{project}/locks", response_model=LockHistory, tags=["locks"], summary="Historial de locks"
    )
    def project_locks(
        project: str,
        svc: Svc,
        workspace: Workspace = "default",
        path: StatePath = default_path,
        limit: Limit = 100,
    ) -> LockHistory:
        ref = StateRef(project, workspace, path)
        s = svc.store.get_summary(ref)
        cur = svc.store.get_lock_current(ref)
        summary = s or {}
        threshold = svc.settings.lock_alert_minutes * 60
        items: list[LockRecord] = []
        for lk in reversed(svc.store.list_locks(ref)):
            active = not lk.get("released_at")
            started = lk.get("acquired_at") or lk.get("acquired_s3")
            t0 = parse_ts(started)
            elapsed = int((svc.now() - t0).total_seconds()) if (t0 and active) else lk.get("duration_s")
            items.append(
                LockRecord(
                    lock_id=lk.get("lock_id", ""),
                    who=lk.get("who", ""),
                    operation=lk.get("operation", ""),
                    terraform_version=lk.get("version", ""),
                    acquired_at=started or "",
                    released_at=lk.get("released_at"),
                    duration_s=elapsed,
                    active=active,
                    alert=active and elapsed is not None and elapsed > threshold,
                )
            )
        return LockHistory(current=svc.lock_out(summary, cur), items=items[:limit])


def register_overview_routes(router: APIRouter, default_path: str) -> None:
    """Active locks, dashboard, facets and search."""

    @router.get("/locks", response_model=ActiveLocks, tags=["locks"], summary="Currently locked projects")
    def active_locks(svc: Svc) -> ActiveLocks:
        return ActiveLocks(threshold_minutes=svc.settings.lock_alert_minutes, items=_active_locks(svc))

    @router.get("/dashboard", response_model=Dashboard, tags=["dashboard"], summary="Aggregated metrics")
    def dashboard(svc: Svc, days: Annotated[int, Query(ge=1, le=90)] = 30) -> Dashboard:
        summaries = [s for s in svc.summaries() if not s.get("deleted")]
        by_type: Counter[str] = Counter()
        by_provider: Counter[str] = Counter()
        by_module: Counter[str] = Counter()
        by_project: Counter[str] = Counter()
        tf_versions: Counter[str] = Counter()
        for s in summaries:
            by_type.update(s.get("by_type", {}))
            by_provider.update(s.get("by_provider", {}))
            by_module.update(s.get("by_module", {}))
            by_project[s["project"]] += int(s.get("resource_count", 0))
            if s.get("terraform_version"):
                tf_versions[s["terraform_version"]] += 1
        today = svc.now().date()
        start = today - timedelta(days=days - 1)
        by_day = svc.store.activity(start.isoformat(), today.isoformat())
        activity = [
            DayActivity(
                day=(d := (start + timedelta(days=n)).isoformat()),
                versions=int(by_day.get(d, {}).get("versions", 0)),
                locks=int(by_day.get(d, {}).get("locks", 0)),
            )
            for n in range(days)
        ]
        locks = _active_locks(svc)
        return Dashboard(
            projects=len({s["project"] for s in summaries}),
            states=len(summaries),
            resources=sum(int(s.get("resource_count", 0)) for s in summaries),
            versions=sum(int(s.get("version_count", 0)) for s in summaries),
            locked=len(locks),
            lock_alerts=sum(1 for lk in locks if lk.alert),
            lock_threshold_minutes=svc.settings.lock_alert_minutes,
            by_type=_top(by_type, 15),
            by_provider=_top(by_provider, 15),
            by_module=_top(by_module, 15),
            by_project=_top(by_project, 15),
            terraform_versions=dict(tf_versions),
            providers_in_use=sorted(by_provider),
            activity=activity,
            locks=locks,
            recent=[project_out(svc, s) for s in summaries[:8]],
        )

    @router.get("/facets", response_model=Facets, tags=["search"], summary="Values for search filters")
    def facets(svc: Svc) -> Facets:
        summaries = [s for s in svc.summaries() if not s.get("deleted")]
        types: Counter[str] = Counter()
        providers: Counter[str] = Counter()
        tfv: Counter[str] = Counter()
        for s in summaries:
            types.update(s.get("by_type", {}))
            providers.update(s.get("by_provider", {}))
            if s.get("terraform_version"):
                tfv[s["terraform_version"]] += 1
        return Facets(
            resource_types=dict(sorted(types.items())),
            terraform_versions=dict(sorted(tfv.items())),
            providers=dict(sorted(providers.items())),
            projects=sorted({s["project"] for s in summaries}),
        )

    @router.get("/search", response_model=SearchResult, tags=["search"], summary="Resource search")
    def search(
        svc: Svc,
        type: Annotated[str | None, Query(description="Tipo exacto, p. ej. aws_s3_bucket")] = None,
        name: Annotated[str | None, Query(description="Exact resource name")] = None,
        module: Annotated[str | None, Query(description="Module (contains); `root` = root")] = None,
        project: str | None = None,
        workspace: str | None = None,
        path: Annotated[str | None, Query(description="Exact path of the state inside the project")] = None,
        attribute_key: Annotated[
            str | None, Query(description="Attribute key (exact or prefix `a.`)")
        ] = None,
        attribute_value: Annotated[str | None, Query(description="Valor de atributo (contiene)")] = None,
        limit: Limit = 100,
        cursor: str | None = None,
    ) -> SearchResult:
        """Searches the current version of each state.

        * `type` uses GSI1, `name` uses GSI2, `project` queries by key; only with attributes is a
          filtered, bounded Scan done.
        """

        def matches(item: dict[str, Any]) -> bool:
            if type and item.get("type") != type:
                return False
            if name and item.get("name") != name:
                return False
            if module:
                mod = item.get("module", "root")
                if module == "root":
                    if mod != "root":
                        return False
                elif (
                    module.lower() not in mod.lower()
                    and module.lower() not in strip_instance_keys(mod).lower()
                ):
                    return False
            if project and item.get("project") != project:
                return False
            if workspace and item.get("workspace") != workspace:
                return False
            if path and item.get("path", svc.default_path) != path:
                return False
            if attribute_key or attribute_value:
                attrs = item.get("attrs", {})
                if not any(
                    (not attribute_key or k == attribute_key or k.startswith(attribute_key + "."))
                    and (not attribute_value or attribute_value.lower() in v.lower())
                    for k, v in attrs.items()
                ):
                    return False
            return True

        hits: list[SearchHit] = []
        start = decode_cursor(cursor)
        last_key = start
        pages = svc.store.search_pages(
            type=type, name=name, project=project, workspace=workspace, path=path, start=start
        )
        for items, next_key in pages:
            last_key = next_key
            for item in items:
                if not matches(item):
                    continue
                attrs = item.get("attrs", {})
                if attribute_key or attribute_value:
                    shown = {
                        k: v
                        for k, v in attrs.items()
                        if (not attribute_key or k == attribute_key or k.startswith(attribute_key + "."))
                        and (not attribute_value or attribute_value.lower() in v.lower())
                    }
                else:
                    shown = {}
                hits.append(
                    SearchHit(
                        project=item["project"],
                        workspace=item["workspace"],
                        path=item.get("path", svc.default_path),
                        address=item["address"],
                        type=item["type"],
                        name=item["name"],
                        module=item.get("module", "root"),
                        provider=item.get("provider", ""),
                        mode=item.get("mode", "managed"),
                        index=item.get("index", ""),
                        attributes=dict(list(shown.items())[:10]),
                    )
                )
            if len(hits) >= limit:
                break
        return SearchResult(items=hits, cursor=encode_cursor(last_key))
