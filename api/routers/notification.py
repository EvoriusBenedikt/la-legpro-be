"""Notification router: persistent inbox, live SSE stream, document unread badges, and access requests."""

from __future__ import annotations

import asyncio
import uuid
from typing import Dict, Literal, Optional

import auth
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from services import doc_notifications, grant_policy, pg_service
from services.notification import (
    create_notification,
    delete_notification,
    ensure_user_notification_tables,
    list_notifications,
    mark_read,
    register_stream,
    unregister_stream,
)

router = APIRouter()


class MuteToggleRequest(BaseModel):
    target_type: Literal["notebook", "document"]
    target_id: str
    muted: bool


class MarkReadRequest(BaseModel):
    notification_id: Optional[str] = None


class AccessRequestCreate(BaseModel):
    target_type: Literal["document", "workspace"]
    target_id: str
    reason: str
    requested_role: Literal["editor", "viewer"] = "editor"


class AccessRequestApprove(BaseModel):
    role: Optional[Literal["editor", "viewer"]] = None
    expires_at: Optional[str] = None


@router.get("/notifications/unread-documents")
def get_unread_documents(current_user: dict = Depends(auth.get_current_user)):
    """Return unread edit/comment notifications grouped by document and notebook."""
    return doc_notifications.get_unread_summary(current_user["id"])


@router.put("/notifications/mute")
def toggle_notification_mute(
    req: MuteToggleRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    """Mute or unmute notifications for a workspace ('notebook') or 'document'."""
    doc_notifications.set_mute(current_user["id"], req.target_type, req.target_id, req.muted)
    return {"status": "ok", "target_type": req.target_type, "target_id": req.target_id, "muted": req.muted}


@router.get("/notifications/inbox")
def get_notification_inbox(
    limit: int = 50,
    current_user: dict = Depends(auth.get_current_user),
):
    """Return persisted inbox notifications (invites, access grants/requests, etc.)."""
    return list_notifications(current_user["id"], limit=max(1, min(100, limit)))


@router.post("/notifications/inbox/read")
def mark_inbox_read(
    req: MarkReadRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    """Mark one or all inbox notifications as read."""
    mark_read(current_user["id"], req.notification_id)
    return {"status": "ok"}


@router.delete("/notifications/inbox/{notification_id}")
def delete_inbox_item(
    notification_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    """Delete a single inbox notification for the caller."""
    delete_notification(current_user["id"], notification_id)
    return {"status": "ok"}


@router.delete("/notifications/inbox")
def clear_inbox(current_user: dict = Depends(auth.get_current_user)):
    """Clear all inbox notifications for the caller."""
    delete_notification(current_user["id"], None)
    return {"status": "ok"}


def _eligible_document_approvers(klasifikasi: str, exclude_user_id: str) -> list[dict]:
    """Return users authorized to approve access requests for the document classification."""
    min_level = 3 if klasifikasi == "Terbatas" else 2
    rows = pg_service.query("SELECT id, username, role FROM users WHERE id != %s", (exclude_user_id,)) or []
    approvers: list[dict] = []
    for row in rows:
        role = (row.get("role") or "pengguna").lower()
        if role == "insinyur ti":
            continue
        if auth.get_role_level(role) >= min_level:
            approvers.append(row)
    return approvers


def _can_approve_document(klasifikasi: str, user: dict) -> bool:
    role = (user.get("role") or "pengguna").lower()
    if role == "insinyur ti":
        return False
    min_level = 3 if klasifikasi == "Terbatas" else 2
    return auth.get_role_level(role) >= min_level


@router.post("/notifications/access-requests")
def create_access_request(
    req: AccessRequestCreate,
    current_user: dict = Depends(auth.get_current_user),
):
    """Submit an access request for a restricted repository document or workspace."""
    ensure_user_notification_tables()
    reason = (req.reason or "").strip()
    if len(reason) < 5:
        raise HTTPException(status_code=400, detail="Alasan permintaan akses wajib diisi (minimal 5 karakter).")

    requester_id = str(current_user["id"])
    requester_name = current_user.get("username") or current_user.get("email") or "Pengguna"

    existing = pg_service.query_one(
        """
        SELECT id FROM access_requests
        WHERE target_type = %s AND target_id = %s AND requester_id = %s AND status = 'pending'
        """,
        (req.target_type, req.target_id, requester_id),
    )
    if existing:
        raise HTTPException(status_code=409, detail="Permintaan akses Anda untuk item ini masih menunggu persetujuan.")

    req_id = f"areq-{uuid.uuid4().hex[:12]}"

    if req.target_type == "document":
        doc = pg_service.query_one(
            "SELECT id::text AS id, judul, klasifikasi FROM regulations WHERE id::text = %s",
            (req.target_id,),
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")

        klasifikasi = doc.get("klasifikasi") or "Umum"
        if klasifikasi not in ("Rahasia", "Terbatas"):
            raise HTTPException(status_code=400, detail="Dokumen ini tidak memerlukan permintaan akses khusus.")

        target_title = doc.get("judul") or req.target_id
        approvers = _eligible_document_approvers(klasifikasi, requester_id)
        if not approvers:
            raise HTTPException(status_code=400, detail="Tidak ada penyetuju yang tersedia untuk dokumen ini.")

        pg_service.execute(
            """
            INSERT INTO access_requests (id, target_type, target_id, target_title, requester_id, reason, requested_role, status)
            VALUES (%s, 'document', %s, %s, %s, %s, 'viewer', 'pending')
            """,
            (req_id, req.target_id, target_title, requester_id, reason),
        )

        for approver in approvers:
            create_notification(
                approver["id"],
                kind="warning",
                event_type="access_request",
                title=f"{requester_name} meminta akses ke dokumen {klasifikasi}: {target_title}",
                description=reason,
                actor_id=requester_id,
                target_type="document",
                target_id=req.target_id,
                request_id=req_id,
                metadata={"klasifikasi": klasifikasi, "target_title": target_title, "requester_name": requester_name},
            )
        return {"status": "pending", "request_id": req_id}

    # Workspace / Contract editor access request -> goes to workspace owner
    ws = pg_service.query_one(
        "SELECT id, user_id, filename, company_name, notebook_id FROM compliance_history WHERE id = %s",
        (req.target_id,),
    )
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace atau dokumen tidak ditemukan.")

    owner_id = str(ws["user_id"])
    if owner_id == requester_id:
        raise HTTPException(status_code=400, detail="Anda adalah pemilik workspace ini.")

    notebook_id = ws.get("notebook_id") or ws["id"]
    target_title = ws.get("company_name") or ws.get("filename") or notebook_id

    pg_service.execute(
        """
        INSERT INTO access_requests (id, target_type, target_id, target_title, requester_id, reason, requested_role, status)
        VALUES (%s, 'workspace', %s, %s, %s, %s, %s, 'pending')
        """,
        (req_id, notebook_id, target_title, requester_id, reason, req.requested_role),
    )

    create_notification(
        owner_id,
        kind="warning",
        event_type="access_request",
        title=f"{requester_name} meminta akses ({req.requested_role}) ke workspace: {target_title}",
        description=reason,
        actor_id=requester_id,
        target_type="workspace",
        target_id=notebook_id,
        request_id=req_id,
        metadata={"target_title": target_title, "requester_name": requester_name, "requested_role": req.requested_role},
    )
    return {"status": "pending", "request_id": req_id}


@router.post("/notifications/access-requests/{request_id}/approve")
def approve_access_request(
    request_id: str,
    body: AccessRequestApprove,
    current_user: dict = Depends(auth.get_current_user),
):
    """Approve a pending access request and notify the requester."""
    ensure_user_notification_tables()
    areq = pg_service.query_one("SELECT * FROM access_requests WHERE id = %s", (request_id,))
    if not areq:
        raise HTTPException(status_code=404, detail="Permintaan akses tidak ditemukan.")
    if areq["status"] != "pending":
        raise HTTPException(status_code=409, detail="Permintaan akses sudah diproses sebelumnya.")

    reviewer_id = str(current_user["id"])
    reviewer_name = current_user.get("username") or current_user.get("email") or "Admin"
    target_title = areq.get("target_title") or areq["target_id"]

    if areq["target_type"] == "document":
        doc = pg_service.query_one(
            "SELECT id::text AS id, judul, klasifikasi FROM regulations WHERE id::text = %s",
            (areq["target_id"],),
        )
        if not doc:
            raise HTTPException(status_code=404, detail="Dokumen tidak ditemukan.")
        klasifikasi = doc.get("klasifikasi") or "Umum"
        if not _can_approve_document(klasifikasi, current_user):
            raise HTTPException(status_code=403, detail="Anda tidak berwenang menyetujui akses untuk klasifikasi dokumen ini.")

        grant_id = str(uuid.uuid4())
        with pg_service.get_conn() as conn:
            conn.execute(
                "INSERT INTO access_grants (id, doc_id, granted_by, granted_to, reason, expires_at) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (grant_id, areq["target_id"], reviewer_id, areq["requester_id"], areq["reason"], body.expires_at or None),
            )
            grantee_row = conn.execute("SELECT username FROM users WHERE id = %s", (areq["requester_id"],)).fetchone()
            grant_policy.record_event(
                conn,
                {
                    "id": grant_id,
                    "doc_id": areq["target_id"],
                    "granted_to": areq["requester_id"],
                    "grantee_name": grantee_row["username"] if grantee_row else None,
                    "judul": doc.get("judul") or target_title,
                },
                "granted",
                current_user,
            )
        granted_role = "viewer"
    else:
        ws = pg_service.query_one(
            "SELECT id, user_id, notebook_id FROM compliance_history WHERE id = %s",
            (areq["target_id"],),
        )
        if not ws or str(ws["user_id"]) != reviewer_id:
            raise HTTPException(status_code=403, detail="Hanya pemilik workspace yang dapat menyetujui permintaan ini.")

        granted_role = body.role or areq.get("requested_role") or "editor"
        notebook_id = ws.get("notebook_id") or ws["id"]
        existing_collab = pg_service.query_one(
            "SELECT id FROM workspace_collaborators WHERE notebook_id = %s AND user_id = %s",
            (notebook_id, areq["requester_id"]),
        )
        if existing_collab:
            pg_service.execute(
                "UPDATE workspace_collaborators SET role = %s WHERE id = %s",
                (granted_role, existing_collab["id"]),
            )
        else:
            count_row = pg_service.query_one(
                "SELECT count(*) FROM workspace_collaborators WHERE notebook_id = %s",
                (notebook_id,),
            )
            cur_count = int(count_row.get("count", 0)) if count_row else 0
            next_color = (cur_count % 5) + 1
            collab_id = f"collab-{uuid.uuid4().hex[:10]}"
            pg_service.execute(
                """
                INSERT INTO workspace_collaborators (id, notebook_id, user_id, invited_by, role, color_index)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (collab_id, notebook_id, areq["requester_id"], reviewer_id, granted_role, next_color),
            )

    pg_service.execute(
        """
        UPDATE access_requests
        SET status = 'approved', granted_role = %s, reviewer_id = %s, reviewed_at = NOW()
        WHERE id = %s
        """,
        (granted_role, reviewer_id, request_id),
    )

    create_notification(
        areq["requester_id"],
        kind="success",
        event_type="access_request_approved",
        title=f"Akses disetujui untuk {target_title}",
        description=f"Disetujui oleh {reviewer_name}" + (f" sebagai {granted_role}" if areq["target_type"] == "workspace" else ""),
        actor_id=reviewer_id,
        target_type=areq["target_type"],
        target_id=areq["target_id"],
        request_id=request_id,
    )
    return {"status": "approved", "request_id": request_id, "granted_role": granted_role}


@router.post("/notifications/access-requests/{request_id}/deny")
def deny_access_request(
    request_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    """One-click deny a pending access request and send a template denial notification."""
    ensure_user_notification_tables()
    areq = pg_service.query_one("SELECT * FROM access_requests WHERE id = %s", (request_id,))
    if not areq:
        raise HTTPException(status_code=404, detail="Permintaan akses tidak ditemukan.")
    if areq["status"] != "pending":
        raise HTTPException(status_code=409, detail="Permintaan akses sudah diproses sebelumnya.")

    reviewer_id = str(current_user["id"])
    target_title = areq.get("target_title") or areq["target_id"]

    if areq["target_type"] == "document":
        doc = pg_service.query_one("SELECT klasifikasi FROM regulations WHERE id::text = %s", (areq["target_id"],))
        klasifikasi = (doc or {}).get("klasifikasi") or "Rahasia"
        if not _can_approve_document(klasifikasi, current_user):
            raise HTTPException(status_code=403, detail="Anda tidak berwenang menolak permintaan akses ini.")
    else:
        ws = pg_service.query_one("SELECT user_id FROM compliance_history WHERE id = %s", (areq["target_id"],))
        if not ws or str(ws["user_id"]) != reviewer_id:
            raise HTTPException(status_code=403, detail="Hanya pemilik workspace yang dapat menolak permintaan ini.")

    pg_service.execute(
        """
        UPDATE access_requests
        SET status = 'denied', reviewer_id = %s, reviewed_at = NOW()
        WHERE id = %s
        """,
        (reviewer_id, request_id),
    )

    create_notification(
        areq["requester_id"],
        kind="error",
        event_type="access_request_denied",
        title=f"Permintaan akses ditolak: {target_title}",
        description="Permintaan akses Anda belum dapat disetujui saat ini.",
        actor_id=reviewer_id,
        target_type=areq["target_type"],
        target_id=areq["target_id"],
        request_id=request_id,
    )
    return {"status": "denied", "request_id": request_id}


MAX_STREAMS_PER_USER = 3
KEEPALIVE_SECONDS = 15
_open_streams: Dict[str, int] = {}


@router.get("/notifications/{user_id}")
async def stream_notifications(
    user_id: str,
    request: Request,
    current_user: dict = Depends(auth.get_current_user),
):
    """
    SSE endpoint that streams live notifications for the authenticated user.
    The client sends the Bearer token via fetch().
    """
    if str(current_user["id"]) != user_id:
        raise HTTPException(status_code=403, detail="Forbidden")

    if _open_streams.get(user_id, 0) >= MAX_STREAMS_PER_USER:
        raise HTTPException(
            status_code=429,
            detail="Too many open notification streams",
            headers={"Retry-After": "30"},
        )
    _open_streams[user_id] = _open_streams.get(user_id, 0) + 1
    queue = register_stream(user_id)

    async def event_stream():
        try:
            while not await request.is_disconnected():
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=KEEPALIVE_SECONDS)
                    yield f"event: notification\ndata: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield "data: keep-alive\n\n"
        finally:
            unregister_stream(user_id, queue)
            remaining = _open_streams.get(user_id, 1) - 1
            if remaining > 0:
                _open_streams[user_id] = remaining
            else:
                _open_streams.pop(user_id, None)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
