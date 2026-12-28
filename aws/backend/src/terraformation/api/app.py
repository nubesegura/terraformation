"""REST API of the AWS edition (FastAPI). Runs in Lambda behind an API Gateway HTTP API via Mangum."""

from __future__ import annotations

import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from typing import Annotated, Any, Literal

from boto3.dynamodb.conditions import Key
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse

from terraformation.api import bedrock
from terraformation.api.schemas import (
    AwsComponent,
    AwsCoverage,
    AwsLinkedOut,
    AwsMapCoverage,
    AwsMapStatus,
    AwsResourceOut,
    AwsResources,
    DiffSummaryOut,
    DiffSummaryRequest,
    MapTypeUsage,
    PlanDetail,
    PlanList,
    PlanPayload,
    PlanResource,
    PlanSummary,
    UnmappedOut,
)
from terraformation.api.services import Services
from terraformation.aws_map.loader import ResourceMap, default_map
from terraformation.aws_map.resolver import ORPHAN_CHILD, Component, Resolution, resolve
from terraformation.keys import DEFAULT_PATH, StateRef
from terraformation.store import plain
from terraformation_core.api.routes import (
    Limit,
    StatePath,
    Workspace,
    diff_versions,
    get_services,
    register_graph_and_lock_routes,
    register_history_routes,
    register_overview_routes,
    set_services,
)
from terraformation_core.store import now_iso

AppMode = Literal["main", "plans", "all"]

Svc = Annotated[Services, Depends(get_services)]


def _ref(project: str, workspace: str, path: str = DEFAULT_PATH) -> StateRef:
    return StateRef(project, workspace, path)


# ---------------------------------------------------------------------------------------------
# Read routes: the common ones and the AWS ones, in the order of the contract
# ---------------------------------------------------------------------------------------------
read = APIRouter(prefix="/api")
register_history_routes(read, DEFAULT_PATH)


@read.post(
    "/projects/{project}/diff/summary",
    response_model=DiffSummaryOut,
    tags=["states"],
    summary="Resumen en lenguaje natural (Bedrock, opcional)",
)
def diff_summary(project: str, body: DiffSummaryRequest, svc: Svc) -> DiffSummaryOut:
    if not svc.settings.enable_bedrock or svc.bedrock is None:
        raise HTTPException(501, "The Bedrock summary is disabled (EnableBedrockSummary=false)")
    d = diff_versions(svc, _ref(project, body.workspace, body.path), body.from_version, body.to_version)
    text = bedrock.summarize_diff(svc.bedrock, svc.settings.bedrock_model_id, d, body.language)
    return DiffSummaryOut(summary=text, model_id=svc.settings.bedrock_model_id)


register_graph_and_lock_routes(read, DEFAULT_PATH)


def _map_status(rmap: ResourceMap) -> AwsMapStatus:
    return AwsMapStatus(
        state=rmap.state,
        stale=rmap.stale,
        reviewed_at=rmap.reviewed_at,
        stale_after_days=rmap.stale_after_days,
        entries=len(rmap.entries),
        issues=rmap.issues[:20],
    )


def _comp(c: Component) -> AwsComponent:
    return AwsComponent(address=c.address, tf_type=c.tf_type, cfn_type=c.cfn_type)


def _resolve_state(svc: Services, ref: StateRef) -> Resolution:
    """Groups the resources of a state. If the map fails, everything stays "unmapped" (fail safe)."""
    return resolve(plain(svc.store.list_resources(ref)), default_map())


@read.get(
    "/projects/{project}/aws-resources",
    response_model=AwsResources,
    tags=["aws-map"],
    summary="AWS resources of a state (Terraform → AWS map)",
)
def aws_resources(
    project: str,
    svc: Svc,
    workspace: Workspace = "default",
    path: StatePath = DEFAULT_PATH,
    max_states: Annotated[int, Query(ge=1, le=50, description="Other states searched for parents")] = 20,
) -> AwsResources:
    """Groups Terraform resources into AWS resources; what the map does not recognize goes in `unmapped`.

    Children whose parent is missing are searched in the other current states of the project.
    """
    ref = _ref(project, workspace, path)
    svc.summary(ref)  # 404 if missing
    items = plain(svc.store.list_resources(ref))
    res = resolve(items, default_map())
    if any(u.reason == ORPHAN_CHILD for u in res.unmapped):
        others, total = svc.other_states_resources(ref, max_states)
        if total:
            res = resolve(items, default_map(), others, total)
    rmap = default_map()
    return AwsResources(
        map=_map_status(rmap),
        coverage=AwsCoverage(**res.coverage()),
        resources=[
            AwsResourceOut(
                cfn_type=g.cfn_type,
                identity=g.identity,
                name=g.name,
                status=g.status,
                primaries=[_comp(c) for c in g.primaries],
                components=[_comp(c) for c in g.components],
            )
            for g in res.groups
        ],
        linked=[AwsLinkedOut(**asdict(k)) for k in res.linked],
        unmapped=[
            UnmappedOut(
                address=u.address, tf_type=u.tf_type, module=u.module, reason=u.reason, detail=u.detail
            )
            for u in res.unmapped
        ],
        helpers=[_comp(c) for c in res.helpers],
        data=[_comp(c) for c in res.data],
    )


@read.get(
    "/aws-map/coverage",
    response_model=AwsMapCoverage,
    tags=["aws-map"],
    summary="Bucket types the map does not cover yet",
)
def aws_map_coverage(svc: Svc, max_states: Annotated[int, Query(ge=1, le=1000)] = 300) -> AwsMapCoverage:
    """Checks the current states of every project and lists the unmapped types."""
    summaries = [s for s in svc.summaries() if not s.get("deleted")]
    chosen = summaries[:max_states]
    rmap = default_map()
    refs = [_ref(s["project"], s["workspace"], s.get("path", DEFAULT_PATH)) for s in chosen]
    with ThreadPoolExecutor(max_workers=8) as pool:
        resolutions = list(pool.map(lambda r: _resolve_state(svc, r), refs))
    count: Counter[str] = Counter()
    seen_in: dict[str, set[int]] = {}
    reasons: dict[str, Counter[str]] = {}
    info: dict[str, tuple[str | None, str | None]] = {}
    unmapped_total = 0
    for n, res in enumerate(resolutions):
        for g in res.groups:
            for c in [*g.primaries, *g.components]:
                count[c.tf_type] += 1
                seen_in.setdefault(c.tf_type, set()).add(n)
                info.setdefault(c.tf_type, (c.cfn_type, g.status))
        for u in res.unmapped:
            unmapped_total += 1
            count[u.tf_type] += 1
            seen_in.setdefault(u.tf_type, set()).add(n)
            reasons.setdefault(u.tf_type, Counter())[u.reason] += 1
    types = [
        MapTypeUsage(
            tf_type=t,
            count=count[t],
            states=len(seen_in[t]),
            mapped=t not in reasons,
            reason=reasons[t].most_common(1)[0][0] if t in reasons else None,
            cfn_type=info.get(t, (None, None))[0],
            status=info.get(t, (None, None))[1],
        )
        for t in sorted(count, key=lambda x: (x not in reasons, -count[x], x))
    ]
    return AwsMapCoverage(
        map=_map_status(rmap),
        states_checked=len(chosen),
        states_total=len(summaries),
        truncated=len(summaries) > len(chosen),
        resources=sum(count.values()),
        resources_unmapped=unmapped_total,
        types_unmapped=len(reasons),
        types=types,
    )


register_overview_routes(read, DEFAULT_PATH)


# ---------------------------------------------------------------------------------------------
# Planes (compatibles con terraboard)
# ---------------------------------------------------------------------------------------------
plans_read = APIRouter(prefix="/api")
plans_write = APIRouter(prefix="/api")

_ACTION_KEY = {
    ("no-op",): "no-op",
    ("create",): "create",
    ("read",): "read",
    ("update",): "update",
    ("delete",): "delete",
    ("delete", "create"): "replace",
    ("create", "delete"): "replace",
}
MAX_PLAN_RESOURCES = 1500


def summarize_plan(
    plan: dict[str, Any],
) -> tuple[dict[str, int], list[PlanResource], list[PlanResource], dict[str, str], bool]:
    counts: Counter[str] = Counter()
    resources: list[PlanResource] = []
    truncated = False
    for rc in plan.get("resource_changes") or []:
        actions = list(rc.get("change", {}).get("actions", []))
        counts[_ACTION_KEY.get(tuple(actions), "other")] += 1
        if actions == ["no-op"]:
            continue
        if len(resources) >= MAX_PLAN_RESOURCES:
            truncated = True
            continue
        resources.append(
            PlanResource(address=rc.get("address", ""), type=rc.get("type", ""), actions=actions)
        )
    outputs = [
        PlanResource(address=name, actions=list(ch.get("actions", [])))
        for name, ch in sorted((plan.get("output_changes") or {}).items())
        if list(ch.get("actions", [])) != ["no-op"]
    ]
    constraints = {
        str(v.get("full_name") or k): str(v.get("version_constraint", ""))
        for k, v in ((plan.get("configuration") or {}).get("provider_config") or {}).items()
        if isinstance(v, dict)
    }
    return dict(counts), resources, outputs, constraints, truncated


def _plan_summary(item: dict[str, Any]) -> PlanSummary:
    return PlanSummary(
        id=item["SK"].removeprefix("PLAN#"),
        lineage=item["PK"].removeprefix("LINEAGE#"),
        created_at=item.get("created_at", ""),
        terraform_version=item.get("terraform_version", ""),
        git_remote=item.get("git_remote", ""),
        git_commit=item.get("git_commit", ""),
        ci_url=item.get("ci_url", ""),
        source=item.get("source", ""),
        counts=item.get("counts", {}),
        exit_code=int(item.get("exit_code", 0)),
    )


@plans_write.post(
    "/plans", response_model=PlanSummary, status_code=201, tags=["plans"], summary="Enviar un plan"
)
def submit_plan(payload: PlanPayload, svc: Svc) -> PlanSummary:
    """Same payload as terraboard. A change summary is stored, not the raw JSON."""
    counts, resources, outputs, constraints, truncated = summarize_plan(payload.plan_json)
    created = now_iso()
    plan_id = f"{created}_{uuid.uuid4().hex[:12]}"
    changed = any(v for k, v in counts.items() if k not in {"no-op", "read"})
    item = {
        "PK": f"LINEAGE#{payload.lineage}",
        "SK": f"PLAN#{plan_id}",
        "created_at": created,
        "terraform_version": payload.terraform_version or str(payload.plan_json.get("terraform_version", "")),
        "git_remote": payload.git_remote,
        "git_commit": payload.git_commit,
        "ci_url": payload.ci_url,
        "source": payload.source,
        "counts": counts,
        "exit_code": 2 if changed else 0,
        "resources": [r.model_dump() for r in resources],
        "outputs": [o.model_dump() for o in outputs],
        "provider_constraints": constraints,
        "truncated": truncated,
    }
    svc.store.table.put_item(Item=item)
    return _plan_summary(item)


@plans_read.get("/plans", response_model=PlanList, tags=["plans"], summary="Plans of a lineage or project")
def list_plans(
    svc: Svc,
    lineage: str | None = None,
    project: str | None = None,
    workspace: str = "default",
    path: str = DEFAULT_PATH,
    limit: Limit = 50,
) -> PlanList:
    if not lineage and project:
        lineage = str(svc.summary(_ref(project, workspace, path)).get("lineage", ""))
    if not lineage:
        raise HTTPException(400, "indica `lineage` o `project`")
    r = svc.store.table.query(
        KeyConditionExpression=Key("PK").eq(f"LINEAGE#{lineage}") & Key("SK").begins_with("PLAN#"),
        ScanIndexForward=False,
        Limit=limit,
    )
    return PlanList(items=[_plan_summary(plain(i)) for i in r["Items"]])


@plans_read.get(
    "/plans/{lineage}/{plan_id}", response_model=PlanDetail, tags=["plans"], summary="Detalle de un plan"
)
def get_plan(lineage: str, plan_id: str, svc: Svc) -> PlanDetail:
    item = svc.store.table.get_item(Key={"PK": f"LINEAGE#{lineage}", "SK": f"PLAN#{plan_id}"}).get("Item")
    if not item:
        raise HTTPException(404, "plan no encontrado")
    item = plain(item)
    return PlanDetail(
        **_plan_summary(item).model_dump(),
        resources=[PlanResource(**r) for r in item.get("resources", [])],
        outputs=[PlanResource(**r) for r in item.get("outputs", [])],
        provider_constraints=item.get("provider_constraints", {}),
        truncated=bool(item.get("truncated", False)),
    )


# ---------------------------------------------------------------------------------------------
def create_app(mode: AppMode = "main") -> FastAPI:
    app = FastAPI(
        title="Terraformation API",
        version="0.1.0",
        description="Read-only API to visualize Terraform states stored in S3.",
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if mode == "all" else None,
    )
    if mode in {"main", "all"}:
        app.include_router(read)
        app.include_router(plans_read)
    if mode in {"plans", "all"}:
        app.include_router(plans_write)

    @app.exception_handler(HTTPException)
    async def _http(_: Any, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)

    return app


__all__ = ["AppMode", "create_app", "get_services", "set_services", "summarize_plan"]
