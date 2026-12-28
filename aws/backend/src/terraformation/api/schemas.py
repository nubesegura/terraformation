"""Schemas of the AWS routes: AI summary, plans and AWS resources."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from terraformation_core.api.schemas import Page


class DiffSummaryRequest(BaseModel):
    workspace: str = "default"
    path: str = "terraform.tfstate"
    from_version: str
    to_version: str
    language: str = "en"


class DiffSummaryOut(BaseModel):
    summary: str
    model_id: str


class PlanPayload(BaseModel):
    """Same payload as Terraboard (POST /api/plans)."""

    lineage: str
    terraform_version: str = ""
    git_remote: str = ""
    git_commit: str = ""
    ci_url: str = ""
    source: str = ""
    plan_json: dict[str, Any] = Field(default_factory=dict)


class PlanResource(BaseModel):
    address: str
    type: str = ""
    actions: list[str]


class PlanSummary(BaseModel):
    id: str
    lineage: str
    created_at: str
    terraform_version: str = ""
    git_remote: str = ""
    git_commit: str = ""
    ci_url: str = ""
    source: str = ""
    counts: dict[str, int] = Field(default_factory=dict)
    exit_code: int = Field(default=0, description="2 if the plan contains changes, 0 otherwise")


class PlanDetail(PlanSummary):
    resources: list[PlanResource] = Field(default_factory=list)
    outputs: list[PlanResource] = Field(default_factory=list)
    provider_constraints: dict[str, str] = Field(default_factory=dict)
    truncated: bool = False


class PlanList(Page):
    items: list[PlanSummary]


# ---- AWS resources (Terraform -> AWS map) --------------------------------------------------
class AwsMapStatus(BaseModel):
    state: Literal["ok", "degraded", "unavailable"]
    stale: bool = Field(
        description="The map has gone more than `stale_after_days` without review (warning only)"
    )
    reviewed_at: str | None = None
    stale_after_days: int
    entries: int
    issues: list[str] = Field(default_factory=list)


class AwsComponent(BaseModel):
    address: str
    tf_type: str
    cfn_type: str | None = Field(
        default=None, description="Equivalent CloudFormation type, if the map specifies it"
    )


class AwsResourceOut(BaseModel):
    cfn_type: str
    identity: str
    name: str
    status: Literal["verified", "provisional"]
    primaries: list[AwsComponent]
    components: list[AwsComponent]


class UnmappedOut(BaseModel):
    address: str
    tf_type: str
    module: str = "root"
    reason: str = Field(
        description=(
            "no_rule | non_aws_provider | missing_identity | missing_parent_ref | "
            "orphan_child | ambiguous_parent | invalid_map_entry | map_unavailable"
        )
    )
    detail: str = ""


class AwsLinkedOut(BaseModel):
    address: str
    tf_type: str
    module: str = "root"
    cfn_type: str | None = None
    target_state_path: str
    target_identity: str
    target_name: str


class AwsCoverage(BaseModel):
    managed_total: int
    mapped: int
    linked: int = Field(default=0, description="Resources whose parent lives in another state")
    unmapped: int
    percent: float
    aws_resources: int
    unmapped_by_reason: dict[str, int]


class AwsResources(BaseModel):
    map: AwsMapStatus
    coverage: AwsCoverage
    resources: list[AwsResourceOut]
    linked: list[AwsLinkedOut] = Field(default_factory=list)
    unmapped: list[UnmappedOut]
    helpers: list[AwsComponent]
    data: list[AwsComponent]


class MapTypeUsage(BaseModel):
    tf_type: str
    count: int = Field(description="Instances of this type across all reviewed states")
    states: int = Field(description="Distinct states where it appears")
    mapped: bool
    reason: str | None = Field(default=None, description="Most frequent 'unmapped' reason (if not mapped)")
    cfn_type: str | None = None
    status: str | None = None


class AwsMapCoverage(BaseModel):
    map: AwsMapStatus
    states_checked: int
    states_total: int
    truncated: bool = Field(description="There are more states than `max_states`: coverage is partial")
    resources: int
    resources_unmapped: int
    types_unmapped: int
    types: list[MapTypeUsage]
