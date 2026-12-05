"""Company email invitation creation, lookup, listing, and revocation helpers."""
from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from fastapi import HTTPException

from services import email_service, pg_service
from services.db_service import log_audit

FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://localhost:5173").rstrip("/")
_INIT_FRONTEND_URL = FRONTEND_URL

_ROLE_LABELS = {
    "pengguna": "Pengguna",
    "manajer": "Manajer",
    "direktur": "Direktur",
    "admin": "Admin",
    "sekretaris perusahaan": "Sekretaris Perusahaan",
    "insinyur ti": "Insinyur TI",
    "super_admin": "Super Admin",
}


def _get_frontend_url() -> str:
    if FRONTEND_URL != _INIT_FRONTEND_URL:
        return (FRONTEND_URL or "http://localhost:5173").rstrip("/")
    return os.environ.get("FRONTEND_URL", FRONTEND_URL or "http://localhost:5173").rstrip("/")


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _is_expired(expires_at: Any, now: Optional[datetime] = None) -> bool:
    if expires_at is None:
        return True
    if isinstance(expires_at, str):
        try:
            expires_at = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
        except ValueError:
            return True
    if isinstance(expires_at, datetime):
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        ref = now or datetime.now(timezone.utc)
        return expires_at <= ref
    return False


def hash_token(raw_token: str) -> str:
    """Return hex-encoded SHA-256 hash of a raw invitation token."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _normalize_email(email: str) -> str:
    normalized = (email or "").strip().lower()
    if not normalized or any(c.isspace() for c in normalized):
        raise HTTPException(status_code=400, detail="Invalid email address")
    local, sep, domain = normalized.partition("@")
    if not sep or not local or not domain or "@" in domain:
        raise HTTPException(status_code=400, detail="Invalid email address")
    return normalized


def _role_label(role: str) -> str:
    return _ROLE_LABELS.get(role, role.title())


def create_invitation(
    company_id: str,
    company_name: str,
    email: str,
    role: str,
    invited_by: str,
    actor_level: int,
    inviter_name: str = "",
) -> dict:
    """Validate role/email, persist a hashed 7-day invitation, and send invite email."""
    import auth  # late import to avoid circularity with auth.py

    normalized_email = _normalize_email(email)
    normalized_role = (role or "").strip().lower()
    if normalized_role not in auth.ROLE_LEVELS:
        raise HTTPException(status_code=400, detail="Unknown role")
    if auth.get_role_level(normalized_role) >= actor_level:
        raise HTTPException(
            status_code=403,
            detail="Cannot invite a user at or above your own role level",
        )

    existing_user = pg_service.query_one(
        "SELECT id FROM users WHERE LOWER(email) = %s AND is_active = TRUE LIMIT 1",
        (normalized_email,),
    )
    if existing_user:
        raise HTTPException(status_code=400, detail="An active user with this email already exists")

    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_token(raw_token)
    invite_id = f"inv_{uuid.uuid4().hex[:12]}"

    rows = pg_service.execute_returning(
        "INSERT INTO company_invitations "
        "(id, company_id, email, role, token_hash, invited_by, expires_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, NOW() + INTERVAL '7 days') "
        "RETURNING id, company_id, email, role, expires_at",
        (invite_id, company_id, normalized_email, normalized_role, token_hash, invited_by),
    )
    row = rows[0] if rows else {
        "id": invite_id,
        "company_id": company_id,
        "email": normalized_email,
        "role": normalized_role,
        "expires_at": datetime.now(timezone.utc) + timedelta(days=7),
    }

    invite_url = f"{_get_frontend_url()}/accept-invite?token={raw_token}"
    email_sent = email_service.send_invite_email(
        to_email=normalized_email,
        company_name=company_name,
        role_label=_role_label(normalized_role),
        invite_url=invite_url,
        inviter_name=inviter_name,
    )
    log_audit(
        invited_by,
        "INVITE_USER",
        row["id"],
        f"email={normalized_email} role={normalized_role}",
        company_id=company_id,
    )

    return {
        "id": row["id"],
        "company_id": row["company_id"],
        "email": row["email"],
        "role": row["role"],
        "expires_at": _iso(row.get("expires_at")),
        "invite_url": invite_url,
        "email_sent": bool(email_sent),
    }


def list_pending_invitations(company_id: str) -> list[dict]:
    """List pending (unaccepted, unrevoked) invitations for a company."""
    rows = pg_service.query(
        "SELECT ci.id, ci.company_id, ci.email, ci.role, ci.invited_by, "
        "       inv.username AS invited_by_username, "
        "       ci.expires_at, ci.created_at "
        "FROM company_invitations ci "
        "LEFT JOIN users inv ON inv.id = ci.invited_by "
        "WHERE ci.company_id = %s "
        "  AND ci.accepted_at IS NULL "
        "  AND ci.revoked_at IS NULL "
        "ORDER BY ci.created_at DESC, ci.id DESC",
        (company_id,),
    )
    return [
        {
            "id": r["id"],
            "company_id": r["company_id"],
            "email": r["email"],
            "role": r["role"],
            "invited_by": r.get("invited_by"),
            "invited_by_username": r.get("invited_by_username"),
            "expires_at": _iso(r.get("expires_at")),
            "created_at": _iso(r.get("created_at")),
            "is_expired": _is_expired(r.get("expires_at")),
        }
        for r in (rows or [])
    ]


def revoke_invitation(invite_id: str, company_id: str, revoked_by: str) -> dict:
    """Revoke a pending company invitation scoped to company_id."""
    rows = pg_service.execute_returning(
        "UPDATE company_invitations "
        "SET revoked_at = NOW() "
        "WHERE id = %s "
        "  AND company_id = %s "
        "  AND accepted_at IS NULL "
        "  AND revoked_at IS NULL "
        "RETURNING id, company_id, email, role, revoked_at",
        (invite_id, company_id),
    )
    if not rows:
        raise HTTPException(status_code=404, detail="Pending invitation not found")
    row = rows[0]
    log_audit(
        revoked_by,
        "REVOKE_INVITATION",
        row["id"],
        f"email={row.get('email') or ''}",
        company_id=company_id,
    )
    return {
        "message": "Invitation revoked",
        "id": row["id"],
        "revoked_at": _iso(row.get("revoked_at")),
    }


def get_valid_invitation(raw_token: str) -> dict:
    """Look up a raw invitation token and reject missing/revoked/accepted/expired ones."""
    token = (raw_token or "").strip()
    if not token:
        raise HTTPException(status_code=404, detail="Invitation not found")
    token_hash = hash_token(token)
    row = pg_service.query_one(
        "SELECT ci.id, ci.company_id, ci.email, ci.role, ci.expires_at, "
        "       ci.accepted_at, ci.revoked_at, "
        "       c.name AS company_name, c.slug AS company_slug "
        "FROM company_invitations ci "
        "JOIN companies c ON c.id = ci.company_id "
        "WHERE ci.token_hash = %s "
        "LIMIT 1",
        (token_hash,),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Invitation not found")
    if row.get("revoked_at") is not None:
        raise HTTPException(status_code=410, detail="Invitation has been revoked")
    if row.get("accepted_at") is not None:
        raise HTTPException(status_code=410, detail="Invitation has already been accepted")
    if _is_expired(row.get("expires_at")):
        raise HTTPException(status_code=410, detail="Invitation has expired")
    return row


def serialize_public_invitation(row: dict) -> dict:
    """Return public metadata for an invitation preview screen."""
    return {
        "email": row["email"],
        "role": row["role"],
        "company_name": row["company_name"],
        "company_slug": row["company_slug"],
        "expires_at": _iso(row.get("expires_at")),
    }
