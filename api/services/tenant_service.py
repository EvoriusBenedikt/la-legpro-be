"""Tenant / company email domain resolution helpers."""
from __future__ import annotations

from typing import Optional

from fastapi import HTTPException

from services import pg_service

PERSONAL_EMAIL_DOMAINS: frozenset[str] = frozenset(
    {
        "gmail.com",
        "yahoo.com",
        "yahoo.co.id",
        "outlook.com",
        "hotmail.com",
        "icloud.com",
        "live.com",
    }
)


def extract_email_domain(email: str) -> str:
    """Return normalized lowercase domain part of an email address."""
    clean = (email or "").strip().lower()
    if "@" not in clean or any(c.isspace() for c in clean):
        raise HTTPException(status_code=400, detail="Invalid email address")
    domain = clean.rsplit("@", 1)[1].strip()
    if not domain:
        raise HTTPException(status_code=400, detail="Invalid email address")
    return domain


def resolve_company_for_email(email: str) -> Optional[dict]:
    """Match an email's domain to an active company, allow personal domains as None,
    or reject unregistered corporate domains with 403.
    """
    domain = extract_email_domain(email)
    row = pg_service.query_one(
        "SELECT id, name, slug, is_active FROM companies "
        "WHERE is_active = TRUE "
        "AND LOWER(%s) = ANY(SELECT LOWER(d) FROM unnest(domains) AS d) "
        "LIMIT 1",
        (domain,),
    )
    if row and row.get("is_active", True):
        return {
            "id": row["id"],
            "name": row["name"],
            "slug": row["slug"],
        }
    if domain in PERSONAL_EMAIL_DOMAINS:
        return None
    raise HTTPException(
        status_code=403,
        detail="Email domain is not registered to any company.",
    )


def _tenant_dict(row: dict) -> dict:
    return {
        "id": row["id"],
        "slug": row["slug"],
        "name": row["name"],
    }


def resolve_admin_tenant(company_slug: Optional[str], current_user: dict) -> dict:
    """Resolve the active tenant context for admin and platform endpoints.

    - ``super_admin`` may target any company by ``company_slug`` (404 if missing),
      or defaults to ``current_user["company_id"]`` / the first active company
      ordered by ``created_at ASC`` (404 if none exist).
    - Non-super-admin callers (``admin``, ``sekretaris perusahaan``) must have
      a ``company_id`` (403 if ``None``) and cannot request another tenant slug
      (403 ``"Cross-tenant access denied"``).
    """
    role = (current_user.get("role") or "").strip().lower()
    slug_clean = (company_slug or "").strip()

    if role in ("super_admin", "developer"):
        if slug_clean:
            row = pg_service.query_one(
                "SELECT id, slug, name, is_active FROM companies "
                "WHERE LOWER(slug) = LOWER(%s) LIMIT 1",
                (slug_clean,),
            )
            if not row:
                raise HTTPException(status_code=404, detail="Company not found")
            return _tenant_dict(row)

        user_company_id = current_user.get("company_id")
        if user_company_id:
            if current_user.get("company_slug") and current_user.get("company_name"):
                return {
                    "id": user_company_id,
                    "slug": current_user["company_slug"],
                    "name": current_user["company_name"],
                }
            row = pg_service.query_one(
                "SELECT id, slug, name FROM companies WHERE id = %s LIMIT 1",
                (user_company_id,),
            )
            if row:
                return _tenant_dict(row)

        row = pg_service.query_one(
            "SELECT id, slug, name FROM companies "
            "WHERE is_active = TRUE "
            "ORDER BY created_at ASC, id ASC LIMIT 1",
            (),
        )
        if not row:
            raise HTTPException(status_code=404, detail="No active company found")
        return _tenant_dict(row)

    company_id = current_user.get("company_id")
    if not company_id:
        raise HTTPException(status_code=403, detail="User is not assigned to any company")

    own_slug = (current_user.get("company_slug") or "").strip()
    if slug_clean and slug_clean.lower() != own_slug.lower():
        raise HTTPException(status_code=403, detail="Cross-tenant access denied")

    return {
        "id": company_id,
        "slug": current_user.get("company_slug"),
        "name": current_user.get("company_name"),
    }
