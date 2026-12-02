"""Centralized RBAC & data-classification policy (Case 20).

Single source of truth for:
- Normalizing Indonesian and English classification labels
  (Umum/PUBLIC -> PUBLIC, Internal/INTERNAL/Rahasia -> INTERNAL,
   Terbatas/CONFIDENTIAL -> CONFIDENTIAL).
- Computing allowed DB klasifikasi values per role level.
- Fail-closed access checks for regulations (role level + active access_grants).
- Batch filtering of regulation IDs across RAG, search, compliance, and KG.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

import auth
from services import pg_service
from services.grant_policy import active_grant_sql, touch_grants

logger = logging.getLogger(__name__)

_PENDING_STATUSES = ("Menunggu Konfirmasi", "Memproses")

_CLASSIFICATION_MAP = {
    "umum": "PUBLIC",
    "public": "PUBLIC",
    "internal": "INTERNAL",
    "rahasia": "INTERNAL",
    "terbatas": "CONFIDENTIAL",
    "confidential": "CONFIDENTIAL",
}

_LEVEL_1_DB = ("Umum", "PUBLIC")
_LEVEL_2_DB = ("Umum", "PUBLIC", "Internal", "INTERNAL", "Rahasia")
_LEVEL_3_DB = ("Umum", "PUBLIC", "Internal", "INTERNAL", "Rahasia", "Terbatas", "CONFIDENTIAL")


def normalize_classification(val: Optional[str]) -> str:
    """Normalize DB klasifikasi to PUBLIC | INTERNAL | CONFIDENTIAL | UNKNOWN."""
    if not val or not isinstance(val, str):
        return "UNKNOWN"
    return _CLASSIFICATION_MAP.get(val.strip().lower(), "UNKNOWN")


def is_admin_blocked(user: Optional[dict]) -> bool:
    """FR-24: system admin cannot access document repository / RAG content."""
    if not user:
        return True
    return (user.get("role") or "").strip().lower() == "admin"


def allowed_db_classifications(role: Optional[str]) -> list[str]:
    """Return raw DB klasifikasi values allowed for the given role."""
    r = (role or "pengguna").strip().lower()
    if r == "admin":
        return []
    level = auth.get_role_level(r)
    if level >= 3:
        return list(_LEVEL_3_DB)
    if level >= 2:
        return list(_LEVEL_2_DB)
    return list(_LEVEL_1_DB)


def has_active_grant(
    user_id: Optional[str],
    doc_id: str,
    *,
    require_full_grant: bool = False,
    touch: bool = True,
) -> bool:
    """Check if user has an active access_grant for doc_id. Fails closed on error."""
    if not user_id or not doc_id:
        return False
    perm_clause = "AND permission = 'full' " if require_full_grant else ""
    try:
        row = pg_service.query_one(
            "SELECT 1 AS ok FROM access_grants "
            f"WHERE doc_id = %s AND granted_to = %s {perm_clause}"
            "AND " + active_grant_sql() + " LIMIT 1",
            (str(doc_id), str(user_id)),
        )
        if row is not None:
            if touch:
                touch_grants(str(user_id), [str(doc_id)])
            return True
        return False
    except Exception as exc:
        logger.warning("rbac_policy.has_active_grant failed closed for doc=%s: %s", doc_id, exc)
        return False


def can_access_regulation(
    user: Optional[dict],
    reg_row: Optional[dict],
    *,
    require_full_grant: bool = False,
    touch: bool = True,
) -> bool:
    """Fail-closed check whether ``user`` can view/use ``reg_row``.

    reg_row should contain ``id``, ``klasifikasi``, and optionally ``status``.
    Unknown/NULL klasifikasi or DB errors ALWAYS return False.
    """
    if not user or not reg_row:
        return False
    if is_admin_blocked(user):
        return False

    role = (user.get("role") or "pengguna").strip().lower()
    level = auth.get_role_level(role)
    status = reg_row.get("status") or ""
    if status in _PENDING_STATUSES and level < 5:
        return False

    klasifikasi = reg_row.get("klasifikasi")
    if not klasifikasi:
        return False

    allowed = set(allowed_db_classifications(role))
    if klasifikasi in allowed:
        return True

    # Also match case-insensitively on normalized tier
    norm = normalize_classification(klasifikasi)
    if norm == "PUBLIC" and level >= 1:
        return True
    if norm == "INTERNAL" and level >= 2:
        return True
    if norm == "CONFIDENTIAL" and level >= 3:
        return True

    reg_id = reg_row.get("id")
    if reg_id is None:
        return False
    return has_active_grant(
        user.get("id"),
        str(reg_id),
        require_full_grant=require_full_grant,
        touch=touch,
    )


def filter_regulation_ids(
    user: Optional[dict],
    reg_ids: Iterable[str | int],
    *,
    require_full_grant: bool = False,
    touch: bool = True,
) -> set[str]:
    """Batch-filter regulation IDs accessible to ``user``. Fails closed on DB error."""
    ids = [str(r) for r in reg_ids if r is not None and str(r).strip()]
    if not ids or not user or is_admin_blocked(user):
        return set()

    role = (user.get("role") or "pengguna").strip().lower()
    level = auth.get_role_level(role)
    user_id = user.get("id")
    allowed_set = set(allowed_db_classifications(role))

    try:
        rows = pg_service.query(
            "SELECT id::text AS id, klasifikasi, status FROM regulations WHERE id::text = ANY(%s)",
            (ids,),
        )
    except Exception as exc:
        logger.warning("rbac_policy.filter_regulation_ids failed closed: %s", exc)
        return set()

    accessible: set[str] = set()
    need_grant_check: list[str] = []

    for row in rows:
        rid = str(row["id"])
        status = row.get("status") or ""
        if status in _PENDING_STATUSES and level < 5:
            continue
        klas = row.get("klasifikasi")
        if klas and klas in allowed_set:
            accessible.add(rid)
        else:
            need_grant_check.append(rid)

    if need_grant_check and user_id:
        perm_clause = "AND permission = 'full' " if require_full_grant else ""
        try:
            grant_rows = pg_service.query(
                "SELECT DISTINCT doc_id FROM access_grants "
                f"WHERE granted_to = %s AND doc_id = ANY(%s) {perm_clause}"
                "AND " + active_grant_sql(),
                (str(user_id), need_grant_check),
            )
            granted_ids = [str(g["doc_id"]) for g in grant_rows if g.get("doc_id")]
            accessible.update(granted_ids)
            if touch and granted_ids:
                touch_grants(str(user_id), granted_ids)
        except Exception as exc:
            logger.warning("rbac_policy grant lookup failed closed: %s", exc)

    return accessible
