from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
import csv
import io
import json
import logging
import os
from datetime import datetime, timezone
from typing import Optional
from pydantic import BaseModel
from psycopg import errors as pg_errors
import auth
from services import invite_service, pg_service, tenant_service
from services.db_service import log_audit
from services.grant_policy import (AUDIT_DETAILS_SEARCH_SQL, active_grant_sql,
                                   redact_audit_details)
from services.request_meta import get_client_ip

router = APIRouter(prefix="/api/admin", tags=["admin"])
logger = logging.getLogger(__name__)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

class KGExclusion(BaseModel):
    entity_name: str

# Per-status cap for the dashboard's doc_details payload: doc_status keeps
# the true totals while each detail list ships at most this many rows. The
# uncapped version serialized the whole corpus (952+ docs, ~1 MB JSON) for
# four 200px scrollable card lists.
DOC_DETAILS_LIMIT = 100


def _resolve_tenant(company_slug: Optional[str], current_user: dict) -> dict:
    slug = company_slug if isinstance(company_slug, str) else None
    return tenant_service.resolve_admin_tenant(slug, current_user)


def _require_kg_rule_role(current_user: dict) -> dict:
    role = (current_user.get("role") or "").strip().lower()
    if role not in ("super_admin", "insinyur ti"):
        raise HTTPException(
            status_code=403,
            detail="Akses ditolak. Fitur ini khusus untuk role Insinyur TI atau Super Admin.",
        )
    return current_user


@router.get("/dashboard")
async def admin_dashboard(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_role("admin")),
):
    """FR-26: Admin-only dashboard with system stats and audit logs."""
    tenant = _resolve_tenant(company_slug, current_user)
    # 1. Document Processing Status & Details (ORDER BY id keeps the
    #    DOC_DETAILS_LIMIT slice deterministic)
    all_docs = pg_service.query(
        "SELECT id, judul, status, nomor, jenis FROM regulations ORDER BY id")
    
    doc_details = {
        "Berlaku": [],
        "Tidak Berlaku": [],
        "Memproses": [],
        "Gagal": []
    }
    
    for d in all_docs:
        s = (d["status"] or "").strip()
        # jenis rides the detail rows (2026-10-12): the dashboard cards show
        # the classification badge (POJK/SEOJK/...) under each title instead
        # of the bare nomor, which carried no information on its own.
        doc_obj = {"id": d["id"], "judul": d["judul"], "nomor": d["nomor"],
                   "jenis": d["jenis"], "status": s}
        
        if s == "Memproses":
            doc_details["Memproses"].append(doc_obj)
        elif s.startswith("Gagal"):
            doc_details["Gagal"].append(doc_obj)
        elif s == "Tidak Berlaku" or "Dicabut" in s:
            doc_details["Tidak Berlaku"].append(doc_obj)
        else:
            doc_details["Berlaku"].append(doc_obj)
            
    doc_status = {
        "Berlaku": len(doc_details["Berlaku"]),
        "Tidak Berlaku": len(doc_details["Tidak Berlaku"]),
        "Memproses": len(doc_details["Memproses"]),
        "Gagal": len(doc_details["Gagal"])
    }

    # Counts above are computed first, then the payload is bounded; the FE
    # shows "Menampilkan N pertama dari M dokumen" when value > len(list).
    doc_details = {k: v[:DOC_DETAILS_LIMIT] for k, v in doc_details.items()}

    # 2. Document Volume by Klasifikasi
    klas_rows = pg_service.query(
        "SELECT klasifikasi, COUNT(*) as count FROM regulations "
        "WHERE klasifikasi IS NOT NULL GROUP BY klasifikasi")
    doc_by_klasifikasi = {r["klasifikasi"]: r["count"] for r in klas_rows}

    # 3. Document Volume by Jenis
    doc_by_jenis = pg_service.query(
        "SELECT jenis, COUNT(*) as count FROM regulations GROUP BY jenis ORDER BY count DESC LIMIT 10")

    # 4. Active Access Grants & Active Users counts (tenant-scoped)
    grants_row = pg_service.query_one(
        "SELECT COUNT(*) AS n FROM access_grants ag "
        "JOIN users recipient ON recipient.id = ag.granted_to "
        "AND recipient.is_active = TRUE "
        "WHERE recipient.company_id = %s AND " + active_grant_sql("ag"),
        (tenant["id"],),
    )
    active_grants = grants_row["n"] if grants_row else 0

    users_row = pg_service.query_one(
        "SELECT COUNT(*) AS n FROM users "
        "WHERE is_active = TRUE AND company_id = %s",
        (tenant["id"],),
    )
    active_users = users_row["n"] if users_row else 0

    contracts_row = pg_service.query_one(
        "SELECT COUNT(*) AS n FROM compliance_history ch "
        "JOIN users u ON u.id = ch.user_id "
        "WHERE u.company_id = %s",
        (tenant["id"],),
    )
    tenant_contracts = contracts_row["n"] if contracts_row else 0

    # 5. (Moved 2026-10-06, critique P1) Audit logs no longer ride this
    #    payload: the LIMIT-100 snapshot could not be paged past the newest
    #    100 rows, date-filtered, or exported. See GET /api/admin/audit-logs
    #    (+ /export) below — the FE audit viewer fetches it directly.

    # 6. System Health (Migration M3: the vector store is the PG chunks
    # table now; the "sqlite"/"chromadb" key names are kept because the
    # frozen FE reads them — both probe PostgreSQL. "sqlite" was hardcoded
    # True until 2026-09-30, which made the DB tile a placebo.)
    db_ok = False
    try:
        pg_service.query_one("SELECT 1")
        db_ok = True
    except Exception as e:
        print(f"Database health check failed: {e}")

    chroma_ok = False
    try:
        pg_service.query_one("SELECT 1 FROM chunks LIMIT 1")
        chroma_ok = True
    except Exception as e:
        print(f"Vector store health check failed: {e}")

    return {
        "company": {
            "id": tenant["id"],
            "name": tenant["name"],
            "slug": tenant["slug"],
        },
        "doc_status": doc_status,
        "doc_details": doc_details,
        "doc_by_klasifikasi": doc_by_klasifikasi,
        "doc_by_jenis": doc_by_jenis,
        "active_grants": active_grants,
        "active_users": active_users,
        "tenant_contracts": tenant_contracts,
        "system_health": {
            "sqlite": db_ok,
            "chromadb": chroma_ok
        }
    }

# GET /api/admin/access-grants (+ mutations, history) moved to
# routers/admin_access_grants.py (migration 012).

@router.get("/kg-exclusions")
async def get_kg_exclusions(current_user: dict = Depends(auth.require_exact_role("insinyur ti"))):
    """FR-30: Get all entity exclusions"""
    _require_kg_rule_role(current_user)
    rows = pg_service.query(
        "SELECT id, entity_name, to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        "FROM kg_exclusions ORDER BY created_at DESC")
    exclusions = [{"id": r["id"], "entity_name": r["entity_name"], "created_at": r["created_at"]} for r in rows]
    return {"exclusions": exclusions}

@router.post("/kg-exclusions")
async def add_kg_exclusion(req: KGExclusion, current_user: dict = Depends(auth.require_exact_role("insinyur ti"))):
    """FR-30: Add entity exclusion and optionally delete existing nodes"""
    _require_kg_rule_role(current_user)
    
    entity_name = req.entity_name.strip()
    if not entity_name:
        raise HTTPException(status_code=400, detail="Entity name is required")
        
    try:
        # Single transaction: exclusion insert + node/edge cleanup commit together.
        with pg_service.get_conn() as conn:
            # Add to exclusion list
            conn.execute("INSERT INTO kg_exclusions (entity_name) VALUES (%s)", (entity_name,))

            # Auto-cleanup: Delete any existing nodes with this exact label (case-insensitive)
            cur = conn.execute("SELECT id FROM kg_nodes WHERE LOWER(label) = LOWER(%s)", (entity_name,))
            nodes_to_delete = [row["id"] for row in cur.fetchall()]

            deleted_nodes = len(nodes_to_delete)
            deleted_edges = 0

            if nodes_to_delete:
                # Delete connected edges (ANY(%s) replaces placeholder building)
                cur = conn.execute(
                    "DELETE FROM kg_edges WHERE source_id = ANY(%s) OR target_id = ANY(%s)",
                    (nodes_to_delete, nodes_to_delete))
                deleted_edges = cur.rowcount
                # Delete the nodes
                conn.execute("DELETE FROM kg_nodes WHERE id = ANY(%s)", (nodes_to_delete,))
    except pg_errors.UniqueViolation:
        raise HTTPException(status_code=400, detail="Entity already in exclusion list")
    except Exception:
        logger.exception("add_kg_exclusion failed")
        raise HTTPException(status_code=500, detail="Internal server error")
        
    return {"message": "Success", "deleted_nodes": deleted_nodes, "deleted_edges": deleted_edges}

@router.delete("/kg-exclusions/{exc_id}")
async def delete_kg_exclusion(exc_id: int, current_user: dict = Depends(auth.require_exact_role("insinyur ti"))):
    """FR-30: Remove entity exclusion"""
    _require_kg_rule_role(current_user)
    pg_service.execute("DELETE FROM kg_exclusions WHERE id = %s", (exc_id,))
    return {"message": "Deleted successfully"}

# ── KG-exclusion blast-radius preview (2026-10-06, critique P2) ────────────

@router.get("/kg-exclusions/preview")
async def preview_kg_exclusion(entity_name: str = Query(..., min_length=1),
                               current_user: dict = Depends(auth.require_exact_role("insinyur ti"))):
    """Dry run of POST /kg-exclusions: the same case-insensitive label match
    the delete uses, counted instead of executed, so the FE confirm dialog
    can state exactly what will be destroyed before the admin commits."""
    _require_kg_rule_role(current_user)
    name = entity_name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="Entity name is required")
    node_ids = [r["id"] for r in pg_service.query(
        "SELECT id FROM kg_nodes WHERE LOWER(label) = LOWER(%s)", (name,))]
    matching_edges = 0
    if node_ids:
        edge_row = pg_service.query_one(
            "SELECT COUNT(*) AS n FROM kg_edges "
            "WHERE source_id = ANY(%s) OR target_id = ANY(%s)",
            (node_ids, node_ids))
        matching_edges = edge_row["n"] if edge_row else 0
    already_excluded = pg_service.query_one(
        "SELECT 1 FROM kg_exclusions WHERE entity_name = %s", (name,)) is not None
    return {
        "entity_name": name,
        "matching_nodes": len(node_ids),
        "matching_edges": matching_edges,
        "already_excluded": already_excluded,
    }

# ── User management (2026-10-06, critique P0) ──────────────────────────────
# PRODUCT.md defines the admin role as "User & role management", but no UI or
# API existed. Access is exact-role admin (user decision): sekretaris
# perusahaan also reaches /api/admin/* via require_role("admin"), but user
# management is deliberately stricter. Actor-relative rule: only accounts
# STRICTLY BELOW the actor's role level can be modified, so an admin (4)
# manages pengguna/manajer/direktur and can never touch another admin,
# sekretaris, insinyur ti, or their own account.

class RoleUpdate(BaseModel):
    role: str

class StatusUpdate(BaseModel):
    is_active: bool

def _user_payload(row: dict, actor: dict) -> dict:
    actor_level = auth.get_role_level(actor.get("role", "pengguna"))
    row_level = auth.get_role_level(row["role"] or "pengguna")
    return {
        "id": row["id"],
        "username": row["username"],
        "email": row["email"],
        "role": row["role"],
        "is_active": row["is_active"],
        "created_at": row["created_at"],
        # Migration 010: last_login / email_verified — absent on pre-migration
        # installs; .get() returns None so the FE handles null gracefully.
        "last_login": row.get("last_login"),
        "email_verified": bool(row.get("email_verified", False)),
        "manageable": row_level < actor_level and row["id"] != actor["id"],
        "is_self": row["id"] == actor["id"],
    }

@router.get("/users")
async def admin_list_users(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """All accounts in the active tenant with actor-relative manageability flags.
    Search/role filtering is FE-side: a small corporate directory in one fetch
    keeps the panel instant instead of round-tripping per keystroke."""
    tenant = _resolve_tenant(company_slug, current_user)
    rows = pg_service.query(
        "SELECT id, username, email, role, is_active, email_verified, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at, "
        "to_char(last_login,  'YYYY-MM-DD HH24:MI:SS') AS last_login "
        "FROM users WHERE company_id = %s ORDER BY LOWER(username)",
        (tenant["id"],),
    )
    return {"users": [_user_payload(r, current_user) for r in rows]}

@router.get("/users/export")
async def admin_export_users(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Download the tenant user directory as CSV (all fields visible to this
    actor). Fails gracefully on pre-migration columns via coalesce."""
    tenant = _resolve_tenant(company_slug, current_user)
    rows = pg_service.query(
        "SELECT id, username, email, role, is_active, email_verified, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at, "
        "to_char(last_login,  'YYYY-MM-DD HH24:MI:SS') AS last_login "
        "FROM users WHERE company_id = %s ORDER BY LOWER(username)",
        (tenant["id"],),
    )
    COLS = ["id", "username", "email", "role", "is_active",
            "email_verified", "created_at", "last_login"]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(COLS)
    for r in rows:
        writer.writerow(["" if r.get(c) is None else r.get(c) for c in COLS])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="users-{stamp}.csv"'},
    )


class InviteCreate(BaseModel):
    email: str
    role: str = "pengguna"


@router.post("/users/invite")
async def admin_invite_user(
    req: InviteCreate,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Invite a user into the resolved tenant company with a role below the actor."""
    tenant = _resolve_tenant(company_slug, current_user)
    actor_level = auth.get_role_level(current_user.get("role", "pengguna"))
    return invite_service.create_invitation(
        company_id=tenant["id"],
        company_name=tenant["name"],
        email=req.email,
        role=req.role,
        invited_by=current_user["id"],
        actor_level=actor_level,
        inviter_name=current_user.get("username") or "",
    )


@router.get("/users/invitations")
async def admin_list_invitations(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """List pending (unaccepted, unrevoked) invitations for the active tenant."""
    tenant = _resolve_tenant(company_slug, current_user)
    return {"invitations": invite_service.list_pending_invitations(tenant["id"])}


@router.post("/users/invitations/{invite_id}/revoke")
async def admin_revoke_invitation(
    invite_id: str,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Revoke a pending invitation scoped to the active tenant."""
    tenant = _resolve_tenant(company_slug, current_user)
    return invite_service.revoke_invitation(invite_id, tenant["id"], current_user["id"])

@router.get("/users/{user_id}")
async def admin_get_user(user_id: str,
                         company_slug: Optional[str] = Query(None),
                         current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Single-user detail for the drawer: includes audit-log activity count
    and last five action types."""
    tenant = _resolve_tenant(company_slug, current_user)
    row = pg_service.query_one(
        "SELECT id, username, email, role, is_active, email_verified, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at, "
        "to_char(last_login,  'YYYY-MM-DD HH24:MI:SS') AS last_login "
        "FROM users WHERE id = %s AND company_id = %s",
        (user_id, tenant["id"]),
    )
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    payload = _user_payload(row, current_user)
    # Recent audit activity (last 5 actions, newest first).
    recent = pg_service.query(
        "SELECT to_char(timestamp, 'YYYY-MM-DD HH24:MI:SS') AS timestamp, "
        "action_type, resource_id, details "
        "FROM audit_logs WHERE user_id = %s ORDER BY id DESC LIMIT 5",
        (user_id,))
    total_row = pg_service.query_one(
        "SELECT COUNT(*) AS n FROM audit_logs WHERE user_id = %s", (user_id,))
    payload["recent_activity"] = [
        {**r, "details": redact_audit_details(r["action_type"], r["details"])}
        for r in recent]
    payload["activity_total"] = total_row["n"] if total_row else 0
    return payload

@router.post("/users/{user_id}/force-logout")
async def admin_force_logout(user_id: str,
                             company_slug: Optional[str] = Query(None),
                             current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Revoke every token the target holds: bumping users.token_version
    (migration 011) makes get_current_user reject all JWTs issued before, so
    their next authenticated request returns 401. The active_sessions delete
    only clears the live-session list shown to admins; it does not revoke
    anything by itself. Does NOT deactivate the account; the user can log
    back in."""
    tenant = _resolve_tenant(company_slug, current_user)
    _managed_target(user_id, current_user, company_id=tenant["id"])
    pg_service.execute("UPDATE users SET token_version = token_version + 1 WHERE id = %s", (user_id,))
    pg_service.execute("DELETE FROM active_sessions WHERE user_id = %s", (user_id,))
    log_audit(current_user["id"], "FORCE_LOGOUT", user_id, "admin force-logout", company_id=tenant["id"])
    return {"message": "Session invalidated"}

@router.post("/users/{user_id}/reset-password")
async def admin_reset_password(user_id: str,
                               company_slug: Optional[str] = Query(None),
                               current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Generate a temporary password and return it once (plain-text, for
    the admin to relay to the user out-of-band). The hash is stored; the
    plain value is never persisted. Uses the same strength rules as
    registration so the user can change it immediately via /change-password."""
    import secrets, string
    tenant = _resolve_tenant(company_slug, current_user)
    target = _managed_target(user_id, current_user, company_id=tenant["id"])
    # Build a password that satisfies validate_password_strength:
    # ≥1 uppercase, ≥1 digit, ≥1 symbol, total 16 chars.
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*()"
    while True:
        pwd = ''.join(secrets.choice(alphabet) for _ in range(16))
        if (any(c.isupper() for c in pwd)
                and any(c.isdigit() for c in pwd)
                and any(c in "!@#$%^&*()" for c in pwd)):
            break
    # token_version bump revokes every JWT issued before the reset.
    pg_service.execute(
        "UPDATE users SET password_hash = %s, token_version = token_version + 1 WHERE id = %s",
        (auth.get_password_hash(pwd), user_id),
    )
    # Also invalidate any live session so the new password takes effect now.
    pg_service.execute("DELETE FROM active_sessions WHERE user_id = %s", (user_id,))
    log_audit(current_user["id"], "RESET_PASSWORD", user_id, target["username"], company_id=tenant["id"])
    return {"message": "Password reset", "temp_password": pwd}

class EmailVerifiedUpdate(BaseModel):
    email_verified: bool

@router.patch("/users/{user_id}/email-verified")
async def admin_set_email_verified(user_id: str, req: EmailVerifiedUpdate,
                                   company_slug: Optional[str] = Query(None),
                                   current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Manually mark/unmark email as verified (migration 010). Useful for
    on-premises installs with no SMTP flow."""
    tenant = _resolve_tenant(company_slug, current_user)
    _managed_target(user_id, current_user, company_id=tenant["id"])
    pg_service.execute(
        "UPDATE users SET email_verified = %s WHERE id = %s",
        (req.email_verified, user_id),
    )
    log_audit(current_user["id"], "SET_EMAIL_VERIFIED", user_id,
              f"email_verified={req.email_verified}", company_id=tenant["id"])
    return {"message": "Updated", "email_verified": req.email_verified}

def _managed_target(user_id: str, current_user: dict, company_id: Optional[str] = None) -> dict:
    """Shared guard chain for the role/status mutations: target exists
    (scoped to company_id when provided), is not the actor, and sits
    strictly below the actor's role level."""
    if company_id:
        target = pg_service.query_one(
            "SELECT id, username, role, is_active, company_id FROM users "
            "WHERE id = %s AND company_id = %s",
            (user_id, company_id),
        )
    else:
        target = pg_service.query_one(
            "SELECT id, username, role, is_active, company_id FROM users WHERE id = %s",
            (user_id,),
        )
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target["id"] == current_user["id"]:
        raise HTTPException(status_code=400, detail="You cannot modify your own account from this panel")
    actor_level = auth.get_role_level(current_user.get("role", "pengguna"))
    if auth.get_role_level(target["role"] or "pengguna") >= actor_level:
        raise HTTPException(
            status_code=403,
            detail="Only accounts below your own role level can be managed")
    return target

@router.patch("/users/{user_id}/role")
async def admin_change_role(user_id: str, req: RoleUpdate,
                            company_slug: Optional[str] = Query(None),
                            current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Promote/demote within the sub-actor slice of the ladder. Takes effect
    on the target's NEXT request: get_current_user re-reads role from the DB
    (auth.py), so the stale 24 h JWT claim cannot outlive the change."""
    tenant = _resolve_tenant(company_slug, current_user)
    new_role = req.role.strip().lower()
    if new_role not in auth.ROLE_LEVELS:
        raise HTTPException(status_code=400, detail="Unknown role")
    actor_level = auth.get_role_level(current_user.get("role", "pengguna"))
    if auth.get_role_level(new_role) >= actor_level:
        raise HTTPException(status_code=403, detail="The new role must be below your own role level")
    target = _managed_target(user_id, current_user, company_id=tenant["id"])
    old_role = (target["role"] or "pengguna").lower()
    if old_role == new_role:
        raise HTTPException(status_code=400, detail="User already has this role")
    # token_version bump: tokens issued under the old role stop working.
    pg_service.execute(
        "UPDATE users SET role = %s, token_version = token_version + 1 WHERE id = %s",
        (new_role, user_id))
    log_audit(current_user["id"], "CHANGE_ROLE", user_id,
              f"{target['username']}: {old_role} -> {new_role}", company_id=tenant["id"])
    return {"message": "Role updated", "id": user_id, "role": new_role}

@router.patch("/users/{user_id}/status")
async def admin_set_status(user_id: str, req: StatusUpdate,
                           company_slug: Optional[str] = Query(None),
                           current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Deactivate/reactivate. Deactivation bites on the target's next request
    (get_current_user checks is_active per request) — no waiting for JWT
    expiry — and drops their active_sessions row."""
    tenant = _resolve_tenant(company_slug, current_user)
    target = _managed_target(user_id, current_user, company_id=tenant["id"])
    if bool(target["is_active"]) == req.is_active:
        raise HTTPException(status_code=400, detail="Account already in this state")
    if req.is_active:
        pg_service.execute("UPDATE users SET is_active = TRUE WHERE id = %s", (user_id,))
    else:
        # Deactivation also bumps token_version so tokens stay dead even if
        # the account is reactivated later.
        pg_service.execute(
            "UPDATE users SET is_active = FALSE, token_version = token_version + 1 WHERE id = %s",
            (user_id,))
        pg_service.execute("DELETE FROM active_sessions WHERE user_id = %s", (user_id,))
    log_audit(current_user["id"],
              "ACTIVATE_USER" if req.is_active else "DEACTIVATE_USER",
              user_id, target["username"], company_id=tenant["id"])
    return {"message": "Status updated", "id": user_id, "is_active": req.is_active}

@router.post("/users/{user_id}/unlock")
async def admin_unlock_user(user_id: str, request: Request,
                            company_slug: Optional[str] = Query(None),
                            current_user: dict = Depends(auth.require_exact_role("admin"))):
    """Clear a login lockout (migration 011) for a managed account: resets
    the failure counters on users and drops any login_attempts rows for that
    username so the next sign-in starts clean."""
    tenant = _resolve_tenant(company_slug, current_user)
    target = _managed_target(user_id, current_user, company_id=tenant["id"])
    pg_service.execute(
        "UPDATE users SET failed_attempts = 0, locked_until = NULL, last_failed_at = NULL "
        "WHERE id = %s", (user_id,))
    pg_service.execute(
        "DELETE FROM login_attempts WHERE username_lower = lower(%s)", (target["username"],))
    log_audit(current_user["id"], "UNLOCK_USER", user_id,
              f"{target['username']} ip={get_client_ip(request)}", company_id=tenant["id"])
    return {"message": "Account unlocked", "id": user_id}


@router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: str,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Permanently delete a managed user account (local or SSO) within the active tenant."""
    tenant = _resolve_tenant(company_slug, current_user)
    target = _managed_target(user_id, current_user, company_id=tenant["id"])
    pg_service.execute("DELETE FROM active_sessions WHERE user_id = %s", (user_id,))
    pg_service.execute(
        "DELETE FROM login_attempts WHERE username_lower = lower(%s)",
        (target["username"],),
    )
    pg_service.execute("DELETE FROM users WHERE id = %s", (user_id,))
    log_audit(
        current_user["id"],
        "DELETE_USER",
        user_id,
        target["username"],
        company_id=tenant["id"],
    )
    return {"message": "User deleted", "id": user_id}

# ── Audit viewer (2026-10-06, critique P1) ─────────────────────────────────
# Server-side pagination, date range, username join, and export replace the
# FE's client-side slicing of the dashboard's old 100-row snapshot. Grammar
# mirrors the engineer-only GET /api/engineer/audit-logs. Access stays at
# require_role("admin") — sekretaris perusahaan could already see audit rows
# via the dashboard payload; only user management is exact-role admin.

AUDIT_FROM_JOIN = "FROM audit_logs a LEFT JOIN users u ON u.id = a.user_id "
AUDIT_SELECT = (
    "SELECT a.id, to_char(a.timestamp, 'YYYY-MM-DD HH24:MI:SS') AS timestamp, "
    "a.user_id, u.username, a.action_type, a.resource_id, a.details ")
EXPORT_COLUMNS = ["id", "timestamp", "user_id", "username",
                  "action_type", "resource_id", "details"]

def _audit_filters(search: Optional[str], action: Optional[str],
                   date_from: Optional[str], date_to: Optional[str],
                   company_id: Optional[str] = None):
    where_sql = "WHERE 1=1"
    params: list = []
    if company_id:
        where_sql += " AND COALESCE(a.company_id, u.company_id) = %s"
        params.append(company_id)
    if search:
        where_sql += (" AND (a.user_id LIKE %s OR u.username LIKE %s "
                      "OR a.resource_id LIKE %s OR " + AUDIT_DETAILS_SEARCH_SQL("a") + " LIKE %s)")
        like = f"%{search}%"
        params.extend([like, like, like, like])
    if action and action != "Semua":
        where_sql += " AND a.action_type = %s"
        params.append(action)
    # date_to is inclusive (< date + 1 day). Values are validated as
    # YYYY-MM-DD before reaching PG so bad input is a 400, not a 500.
    for value, clause in ((date_from, " AND a.timestamp >= %s::date"),
                          (date_to, " AND a.timestamp < (%s::date + INTERVAL '1 day')")):
        if value:
            try:
                datetime.strptime(value, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="Dates must use the YYYY-MM-DD format")
            where_sql += clause
            params.append(value)
    return where_sql, params

@router.get("/audit-logs")
async def admin_audit_logs(
    search: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_role("admin")),
):
    """Paginated audit feed with username join (rows keep user_id; username
    is NULL for accounts that no longer exist — the FE falls back to the
    UUID)."""
    tenant = _resolve_tenant(company_slug, current_user)
    where_sql, params = _audit_filters(search, action, date_from, date_to, company_id=tenant["id"])
    total_row = pg_service.query_one(
        f"SELECT COUNT(*) AS n {AUDIT_FROM_JOIN}{where_sql}", params)
    total = total_row["n"] if total_row else 0
    # id DESC == chronological DESC (identity follows insertion order) —
    # same ordering note as engineer.get_audit_logs.
    logs = pg_service.query(
        f"{AUDIT_SELECT}{AUDIT_FROM_JOIN}{where_sql} ORDER BY a.id DESC LIMIT %s OFFSET %s",
        params + [page_size, (page - 1) * page_size])
    for r in logs:
        r["details"] = redact_audit_details(r["action_type"], r["details"])
    action_types = [r["action_type"] for r in pg_service.query(
        f"SELECT DISTINCT a.action_type {AUDIT_FROM_JOIN}"
        "WHERE a.action_type IS NOT NULL AND COALESCE(a.company_id, u.company_id) = %s "
        "ORDER BY a.action_type",
        [tenant["id"]])]
    return {"logs": logs, "total": total, "page": page,
            "page_size": page_size, "action_types": action_types}

@router.get("/audit-logs/export")
async def admin_audit_export(
    fmt: str = Query("csv", alias="format"),
    search: Optional[str] = Query(None),
    action: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_role("admin")),
):
    """Download the FULL filtered set (not just the visible page) as CSV or
    JSON. Bounded at 100k rows — an unfiltered dump is the whole table, and
    the cap keeps memory sane on any realistic corpus."""
    tenant = _resolve_tenant(company_slug, current_user)
    if fmt not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="format must be csv or json")
    where_sql, params = _audit_filters(search, action, date_from, date_to, company_id=tenant["id"])
    rows = pg_service.query(
        f"{AUDIT_SELECT}{AUDIT_FROM_JOIN}{where_sql} ORDER BY a.id DESC LIMIT 100000",
        params)
    for r in rows:
        r["details"] = redact_audit_details(r["action_type"], r["details"])
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    disposition = f'attachment; filename="audit-logs-{stamp}.{fmt}"'
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(EXPORT_COLUMNS)
        for r in rows:
            writer.writerow(["" if r.get(c) is None else r.get(c) for c in EXPORT_COLUMNS])
        return Response(content=buf.getvalue(),
                        media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": disposition})
    return Response(content=json.dumps(rows, ensure_ascii=False, indent=2),
                    media_type="application/json; charset=utf-8",
                    headers={"Content-Disposition": disposition})


QA_EXPORT_COLUMNS = [
    "id", "created_at", "user_id", "username", "flow_type",
    "primary_topic", "secondary_topics", "topic_source",
    "session_id", "chat_message_id", "workspace_id", "report_id", "doc_id",
    "question_text", "answer_text", "sources_json",
    "model_name", "tokens_used", "latency_ms", "feedback", "feedback_note", "feedback_at",
]


@router.get("/qa-audit-logs")
async def admin_qa_audit_logs(
    search: Optional[str] = Query(None),
    user: Optional[str] = Query(None),
    flow_type: Optional[str] = Query(None),
    topic: Optional[str] = Query(None),
    feedback: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Admin-only paginated Q&A + user feedback audit log."""
    tenant = _resolve_tenant(company_slug, current_user)
    from services.qa_audit_service import query_qa_audit_logs
    return query_qa_audit_logs(
        page=page,
        page_size=page_size,
        search=search,
        user_filter=user,
        flow_type=flow_type,
        topic=topic,
        feedback=feedback,
        date_from=date_from,
        date_to=date_to,
        company_id=tenant["id"],
    )


@router.get("/qa-audit-logs/export")
async def admin_qa_audit_export(
    fmt: str = Query("csv", alias="format"),
    search: Optional[str] = Query(None),
    user: Optional[str] = Query(None),
    flow_type: Optional[str] = Query(None),
    topic: Optional[str] = Query(None),
    feedback: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Admin-only CSV/JSON export of filtered Q&A + feedback audit rows."""
    tenant = _resolve_tenant(company_slug, current_user)
    if fmt not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="format must be csv or json")
    from services.qa_audit_service import export_qa_audit_logs
    rows = export_qa_audit_logs(
        search=search,
        user_filter=user,
        flow_type=flow_type,
        topic=topic,
        feedback=feedback,
        date_from=date_from,
        date_to=date_to,
        company_id=tenant["id"],
    )
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    disposition = f'attachment; filename="qa-audit-logs-{stamp}.{fmt}"'
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(QA_EXPORT_COLUMNS)
        for r in rows:
            out_row = []
            for c in QA_EXPORT_COLUMNS:
                val = r.get(c)
                if val is None:
                    out_row.append("")
                elif isinstance(val, (dict, list)):
                    out_row.append(json.dumps(val, ensure_ascii=False))
                else:
                    out_row.append(val)
            writer.writerow(out_row)
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": disposition},
        )
    return Response(
        content=json.dumps(rows, ensure_ascii=False, indent=2, default=str),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )


@router.get("/qa-analytics")
async def admin_qa_analytics(
    period: str = Query("30d"),
    min_rated: int = Query(3, ge=1, le=50),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(auth.require_exact_role("admin")),
):
    """Admin-only Q&A analytics: most asked by topic, trend per period, and topic satisfaction."""
    tenant = _resolve_tenant(company_slug, current_user)
    if period not in ("7d", "30d", "90d"):
        raise HTTPException(status_code=400, detail="period must be 7d, 30d, or 90d")
    from services.qa_audit_service import get_qa_analytics
    return get_qa_analytics(period=period, min_rated=min_rated, company_id=tenant["id"])


# ── Case 22: Unified Traceability Bundle & Export ─────────────────────────────

def _require_audit_or_sec(current_user: dict = Depends(auth.get_current_user)) -> dict:
    role = (current_user.get("role") or "").strip().lower()
    if role not in ("admin", "sekretaris perusahaan", "super_admin"):
        raise HTTPException(status_code=403, detail="Hanya Admin atau Sekretaris Perusahaan yang dapat mengakses jejak audit.")
    return current_user


def _build_traceability_bundle(report_id: str) -> dict:
    qa_turns = pg_service.query(
        "SELECT id, created_at, user_id, username_snapshot, flow_type, "
        "question_text, answer_text, sources_json, model_name, tokens_used, latency_ms, feedback "
        "FROM ai_qa_audit_logs WHERE report_id = %s ORDER BY created_at ASC, id ASC",
        (report_id,),
    )
    draft_versions = pg_service.query(
        "SELECT id, version_number, title, author_name, created_at "
        "FROM document_editor_versions WHERE report_id = %s ORDER BY version_number ASC",
        (report_id,),
    )
    comments = pg_service.query(
        "SELECT id, author_name, selected_text, comment_text, resolved, created_at, updated_at "
        "FROM document_editor_comments WHERE report_id = %s ORDER BY created_at ASC",
        (report_id,),
    )
    audit_events = pg_service.query(
        "SELECT id, timestamp, user_id, action_type, resource_id, details "
        "FROM audit_logs WHERE resource_id = %s ORDER BY timestamp ASC, id ASC",
        (report_id,),
    )
    return {
        "report_id": report_id,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "qa_turns": qa_turns,
        "draft_versions": draft_versions,
        "comments": comments,
        "audit_events": audit_events,
    }


def _verify_report_tenant(report_id: str, tenant_id: str) -> None:
    """Verify report ownership belongs to tenant_id via compliance_history or ai_qa_audit_logs."""
    owner_row = pg_service.query_one(
        "SELECT u.company_id "
        "FROM compliance_history ch "
        "LEFT JOIN users u ON u.id = ch.user_id "
        "WHERE ch.id = %s LIMIT 1",
        (report_id,),
    )
    if owner_row is not None:
        owner_company = owner_row.get("company_id")
        if owner_company == tenant_id:
            return
        if owner_company is not None:
            raise HTTPException(status_code=404, detail="Report not found")

    qa_row = pg_service.query_one(
        "SELECT COALESCE(q.company_id, u.company_id) AS company_id "
        "FROM ai_qa_audit_logs q "
        "LEFT JOIN users u ON u.id = q.user_id "
        "WHERE q.report_id = %s "
        "ORDER BY q.id ASC LIMIT 1",
        (report_id,),
    )
    if qa_row and qa_row.get("company_id") == tenant_id:
        return
    raise HTTPException(status_code=404, detail="Report not found")


@router.get("/traceability/{report_id}")
async def get_traceability_bundle(
    report_id: str,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(_require_audit_or_sec),
):
    """Unified audit & traceability bundle for a workspace/report (Case 22)."""
    tenant = _resolve_tenant(company_slug, current_user)
    _verify_report_tenant(report_id, tenant["id"])
    return _build_traceability_bundle(report_id)


@router.get("/traceability/{report_id}/export")
async def export_traceability_bundle(
    report_id: str,
    format: str = Query("json"),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(_require_audit_or_sec),
):
    """Export unified traceability timeline as JSON or CSV (Case 22)."""
    tenant = _resolve_tenant(company_slug, current_user)
    fmt = format.lower()
    if fmt not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="format must be json or csv")
    _verify_report_tenant(report_id, tenant["id"])
    bundle = _build_traceability_bundle(report_id)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    disposition = f'attachment; filename="traceability-{report_id}-{stamp}.{fmt}"'
    if fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(["category", "timestamp", "actor", "summary", "sources_or_details"])
        for q in bundle["qa_turns"]:
            writer.writerow([
                "qa_turn",
                q.get("created_at"),
                q.get("username_snapshot") or q.get("user_id"),
                (q.get("question_text") or "")[:200],
                json.dumps(q.get("sources_json"), ensure_ascii=False, default=str) if q.get("sources_json") else "",
            ])
        for v in bundle["draft_versions"]:
            writer.writerow([
                "draft_version",
                v.get("created_at"),
                v.get("author_name"),
                f"v{v.get('version_number')}: {v.get('title')}",
                v.get("id"),
            ])
        for c in bundle["comments"]:
            writer.writerow([
                "review_comment",
                c.get("created_at"),
                c.get("author_name"),
                (c.get("comment_text") or "")[:200],
                f"resolved={c.get('resolved')}",
            ])
        for ev in bundle["audit_events"]:
            writer.writerow([
                "audit_event",
                ev.get("timestamp"),
                ev.get("user_id"),
                ev.get("action_type"),
                ev.get("details") or "",
            ])
        return Response(
            content=buf.getvalue(),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": disposition},
        )
    return Response(
        content=json.dumps(bundle, ensure_ascii=False, indent=2, default=str),
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": disposition},
    )


# ── Case 24: Data Retention & Security Posture ────────────────────────────────

@router.post("/retention/run")
async def trigger_retention_sweep(
    current_user: dict = Depends(_require_audit_or_sec),
):
    """Run configurable data retention sweep (Case 24)."""
    from services.retention_service import run_retention_sweep
    return run_retention_sweep(actor_user_id=str(current_user.get("id") or "admin"))


@router.get("/security-posture")
async def admin_security_posture(
    current_user: dict = Depends(auth.get_current_user),
):
    """Return non-secret security & deployment compliance posture flags (Case 24)."""
    role = (current_user.get("role") or "").strip().lower()
    if role not in ("admin", "insinyur ti", "sekretaris perusahaan", "super_admin"):
        raise HTTPException(status_code=403, detail="Akses ditolak.")
    from services.retention_service import get_security_posture
    return get_security_posture()
