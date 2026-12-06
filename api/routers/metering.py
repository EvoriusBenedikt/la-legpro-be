"""AI Metering & Quotas API router (tenant admin + super_admin/developer)."""

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from auth import get_current_user, require_role
from services.metering_service import (
    get_platform_metering_overview,
    get_tenant_metering,
    update_company_quota,
    update_global_metering_config,
)
from services.tenant_service import resolve_admin_tenant

router = APIRouter(tags=["metering"])


def _require_platform_admin(current_user: dict = Depends(get_current_user)) -> dict:
    role = (current_user.get("role") or "").strip().lower()
    if role not in ("super_admin", "developer"):
        raise HTTPException(status_code=403, detail="Super Admin or Developer access required")
    return current_user


class CompanyQuotaUpdateRequest(BaseModel):
    tier: str = "starter"
    monthly_docs_limit: Optional[int] = None
    monthly_ocr_pages_limit: Optional[int] = None
    monthly_tokens_limit: Optional[int] = None
    soft_cap_pct: int = 80
    enforce_hard_cap: bool = False


class MeteringConfigUpdateRequest(BaseModel):
    idr_per_1k_input_tokens: float = 15.0
    idr_per_1k_output_tokens: float = 60.0
    idr_per_ocr_page: float = 150.0
    idr_per_document: float = 500.0
    default_soft_cap_pct: int = 80


@router.get("/api/admin/metering")
def get_admin_metering(
    company_slug: Optional[str] = Query(None),
    month: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    role = (current_user.get("role") or "").strip().lower()
    include_costs = role in ("super_admin", "developer")
    data = get_tenant_metering(tenant["id"], month=month, include_costs=include_costs)
    data["company"] = {"id": tenant["id"], "name": tenant["name"], "slug": tenant["slug"]}
    return data


@router.get("/api/platform/metering")
def get_platform_metering(
    month: Optional[str] = Query(None),
    _actor: dict = Depends(_require_platform_admin),
):
    return get_platform_metering_overview(month=month)


@router.put("/api/platform/metering/companies/{company_id}")
def put_company_quota(
    company_id: str,
    body: CompanyQuotaUpdateRequest,
    actor: dict = Depends(_require_platform_admin),
):
    return update_company_quota(company_id, body.model_dump(), actor["id"])


@router.put("/api/platform/metering/config")
def put_metering_config(
    body: MeteringConfigUpdateRequest,
    actor: dict = Depends(_require_platform_admin),
):
    return update_global_metering_config(body.model_dump(), actor["id"])
