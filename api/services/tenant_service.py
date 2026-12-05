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
