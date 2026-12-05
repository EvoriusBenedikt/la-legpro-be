"""Super-admin platform companies management API (/api/platform/companies)."""
from __future__ import annotations

import re
import uuid
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException
from psycopg import errors as pg_errors
from pydantic import BaseModel, Field, field_validator

import auth
from services import invite_service, pg_service
from services.db_service import log_audit

router = APIRouter(prefix="/api/platform/companies", tags=["platform-companies"])

_SLUG_RE = re.compile(r"^[a-z0-9-]+\Z")


def _clean_name(value: str) -> str:
    cleaned = (value or "").strip()
    if not cleaned:
        raise ValueError("Company name cannot be empty")
    return cleaned


def _normalize_domains(domains: list[str]) -> list[str]:
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in domains:
        dom = (raw or "").strip().lower()
        if not dom or "@" in dom or "/" in dom or ":" in dom or any(c.isspace() for c in dom):
            raise ValueError(f"Invalid domain: {raw!r}")
        if dom not in seen:
            seen.add(dom)
            normalized.append(dom)
    return normalized


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _serialize_company(row: dict, *, include_counts: bool = False) -> dict:
    payload = {
        "id": row["id"],
        "name": row["name"],
        "slug": row["slug"],
        "domains": list(row.get("domains") or []),
        "is_active": bool(row.get("is_active", True)),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }
    if include_counts or "user_count" in row or "admin_count" in row:
        payload["user_count"] = int(row.get("user_count") or 0)
        payload["admin_count"] = int(row.get("admin_count") or 0)
    return payload


class CompanyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    slug: str = Field(..., min_length=1, max_length=64)
    domains: list[str] = Field(default_factory=list)
    is_active: bool = True

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        return _clean_name(v)

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, v: str) -> str:
        if not _SLUG_RE.fullmatch(v or ""):
            raise ValueError("Slug must match ^[a-z0-9-]+$")
        return v

    @field_validator("domains")
    @classmethod
    def validate_domains(cls, v: list[str]) -> list[str]:
        return _normalize_domains(v)


class CompanyUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    domains: Optional[list[str]] = None
    is_active: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        return _clean_name(v)

    @field_validator("domains")
    @classmethod
    def validate_domains(cls, v: Optional[list[str]]) -> Optional[list[str]]:
        if v is None:
            return None
        return _normalize_domains(v)


@router.get("")
@router.get("/", include_in_schema=False)
def list_companies(
    current_user: dict = Depends(auth.require_exact_role("super_admin")),
):
    """List all tenant companies with user and admin counts."""
    rows = pg_service.query(
        "SELECT c.id, c.name, c.slug, c.domains, c.is_active, c.created_at, c.updated_at, "
        "       COUNT(u.id)::int AS user_count, "
        "       COUNT(u.id) FILTER (WHERE LOWER(COALESCE(u.role, '')) = 'admin')::int AS admin_count "
        "FROM companies c "
        "LEFT JOIN users u ON u.company_id = c.id "
        "GROUP BY c.id, c.name, c.slug, c.domains, c.is_active, c.created_at, c.updated_at "
        "ORDER BY c.created_at ASC, c.id ASC"
    )
    return {"companies": [_serialize_company(r, include_counts=True) for r in (rows or [])]}


@router.post("")
@router.post("/", include_in_schema=False)
def create_company(
    body: CompanyCreate,
    current_user: dict = Depends(auth.require_exact_role("super_admin")),
):
    """Create a new tenant company."""
    existing = pg_service.query_one(
        "SELECT id FROM companies WHERE LOWER(slug) = LOWER(%s) LIMIT 1",
        (body.slug,),
    )
    if existing:
        raise HTTPException(status_code=400, detail="Company slug already exists")

    company_id = f"comp_{uuid.uuid4().hex[:12]}"
    try:
        rows = pg_service.execute_returning(
            "INSERT INTO companies (id, name, slug, domains, is_active) "
            "VALUES (%s, %s, %s, %s::text[], %s) "
            "RETURNING id, name, slug, domains, is_active, created_at, updated_at",
            (company_id, body.name, body.slug, body.domains, body.is_active),
        )
    except pg_errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="Company slug already exists")

    row = rows[0] if rows else {
        "id": company_id,
        "name": body.name,
        "slug": body.slug,
        "domains": body.domains,
        "is_active": body.is_active,
        "created_at": None,
        "updated_at": None,
    }
    log_audit(
        current_user["id"],
        "CREATE_COMPANY",
        row["id"],
        f"slug={row['slug']} domains={','.join(body.domains)}",
    )
    return {"company": _serialize_company(row, include_counts=True)}


@router.patch("/{company_id}")
def update_company(
    company_id: str,
    body: CompanyUpdate,
    current_user: dict = Depends(auth.require_exact_role("super_admin")),
):
    """Update a company's name, domains, or active status."""
    existing = pg_service.query_one(
        "SELECT id, name, slug, domains, is_active, created_at, updated_at "
        "FROM companies WHERE id = %s LIMIT 1",
        (company_id,),
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Company not found")

    sets: list[str] = []
    params: list[Any] = []
    if body.name is not None:
        sets.append("name = %s")
        params.append(body.name)
    if body.domains is not None:
        sets.append("domains = %s::text[]")
        params.append(body.domains)
    if body.is_active is not None:
        sets.append("is_active = %s")
        params.append(body.is_active)

    if not sets:
        return {"company": _serialize_company(existing)}

    sets.append("updated_at = NOW()")
    params.append(company_id)
    rows = pg_service.execute_returning(
        f"UPDATE companies SET {', '.join(sets)} WHERE id = %s "
        "RETURNING id, name, slug, domains, is_active, created_at, updated_at",
        tuple(params),
    )
    updated = rows[0] if rows else existing
    log_audit(
        current_user["id"],
        "UPDATE_COMPANY",
        company_id,
        f"slug={updated['slug']} is_active={updated['is_active']}",
    )
    return {"company": _serialize_company(updated)}


class InviteAdminRequest(BaseModel):
    email: str


@router.post("/{company_id}/invite-admin")
def invite_company_admin(
    company_id: str,
    body: InviteAdminRequest,
    current_user: dict = Depends(auth.require_exact_role("super_admin")),
):
    """Invite an initial or additional admin for a tenant company."""
    company = pg_service.query_one(
        "SELECT id, name, slug, is_active FROM companies WHERE id = %s LIMIT 1",
        (company_id,),
    )
    if not company:
        raise HTTPException(status_code=404, detail="Company not found")
    return invite_service.create_invitation(
        company_id=company["id"],
        company_name=company["name"],
        email=body.email,
        role="admin",
        invited_by=current_user["id"],
        actor_level=7,
        inviter_name=current_user.get("username") or "",
    )
