"""Persistent user notification store and live asyncio SSE hub."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from services import pg_service

_TABLES_ENSURED = False

# user_id -> list of (event_loop, asyncio.Queue)
_streams: Dict[str, List[Tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}


def ensure_user_notification_tables() -> None:
    """Idempotently ensure user_notifications and access_requests exist."""
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return
    try:
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS access_requests (
                id             TEXT PRIMARY KEY,
                target_type    TEXT NOT NULL CHECK (target_type IN ('document', 'workspace')),
                target_id      TEXT NOT NULL,
                target_title   TEXT,
                requester_id   TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                reason         TEXT NOT NULL,
                requested_role TEXT NOT NULL DEFAULT 'editor',
                granted_role   TEXT,
                status         TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'denied')),
                reviewer_id    TEXT REFERENCES users(id) ON DELETE SET NULL,
                reviewed_at    TIMESTAMPTZ,
                created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_access_requests_target
                ON access_requests (target_type, target_id, status);

            CREATE INDEX IF NOT EXISTS idx_access_requests_requester
                ON access_requests (requester_id, created_at DESC);

            CREATE TABLE IF NOT EXISTS user_notifications (
                id            TEXT PRIMARY KEY,
                recipient_id  TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                actor_id      TEXT REFERENCES users(id) ON DELETE SET NULL,
                kind          TEXT NOT NULL DEFAULT 'info',
                event_type    TEXT NOT NULL,
                title         TEXT NOT NULL,
                description   TEXT,
                target_type   TEXT,
                target_id     TEXT,
                request_id    TEXT REFERENCES access_requests(id) ON DELETE SET NULL,
                metadata_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                is_read       BOOLEAN NOT NULL DEFAULT false,
                created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
            );

            CREATE INDEX IF NOT EXISTS idx_user_notifications_recipient
                ON user_notifications (recipient_id, is_read, created_at DESC);
            """
        )
        _TABLES_ENSURED = True
    except Exception as e:
        print(f"[UserNotifications] Table initialization warning: {e}")


def register_stream(user_id: str) -> asyncio.Queue:
    """Register an SSE queue for the given user on the current running loop."""
    loop = asyncio.get_running_loop()
    q: asyncio.Queue = asyncio.Queue(maxsize=100)
    _streams.setdefault(str(user_id), []).append((loop, q))
    return q


def unregister_stream(user_id: str, q: asyncio.Queue) -> None:
    """Remove an SSE queue on disconnect."""
    uid = str(user_id)
    entries = _streams.get(uid)
    if not entries:
        return
    remaining = [(lp, queue) for lp, queue in entries if queue is not q]
    if remaining:
        _streams[uid] = remaining
    else:
        _streams.pop(uid, None)


def _push_live(recipient_id: str, payload: Dict[str, Any]) -> None:
    """Thread-safe push of a notification payload to active SSE queues."""
    entries = _streams.get(str(recipient_id))
    if not entries:
        return
    serialized = json.dumps(payload, default=str)
    for loop, q in list(entries):
        try:
            loop.call_soon_threadsafe(_enqueue_nowait, q, serialized)
        except Exception:
            pass


def _enqueue_nowait(q: asyncio.Queue, item: str) -> None:
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        try:
            q.get_nowait()
            q.put_nowait(item)
        except Exception:
            pass


def create_notification(
    recipient_id: str,
    *,
    kind: str = "info",
    event_type: str,
    title: str,
    description: Optional[str] = None,
    actor_id: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    request_id: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Persist a notification for recipient_id and push it to live SSE streams."""
    if not recipient_id:
        return None
    ensure_user_notification_tables()

    notif_id = f"notif-{uuid.uuid4().hex[:14]}"
    now_iso = datetime.now(timezone.utc).isoformat()
    meta_dict = metadata or {}

    try:
        pg_service.execute(
            """
            INSERT INTO user_notifications (
                id, recipient_id, actor_id, kind, event_type, title, description,
                target_type, target_id, request_id, metadata_json, is_read
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, false)
            """,
            (
                notif_id,
                str(recipient_id),
                str(actor_id) if actor_id else None,
                kind,
                event_type,
                title,
                description,
                target_type,
                target_id,
                request_id,
                json.dumps(meta_dict),
            ),
        )
    except Exception as e:
        print(f"[UserNotifications] Failed to persist notification: {e}")
        return None

    payload: Dict[str, Any] = {
        "id": notif_id,
        "recipient_id": str(recipient_id),
        "actor_id": str(actor_id) if actor_id else None,
        "kind": kind,
        "event_type": event_type,
        "title": title,
        "description": description,
        "target_type": target_type,
        "target_id": target_id,
        "request_id": request_id,
        "metadata": meta_dict,
        "is_read": False,
        "created_at": now_iso,
        "request_status": "pending" if request_id else None,
    }
    _push_live(str(recipient_id), payload)
    return payload


def list_notifications(user_id: str, limit: int = 50) -> Dict[str, Any]:
    """Return recent notifications for user_id plus unread count."""
    ensure_user_notification_tables()
    rows = pg_service.query(
        """
        SELECT
            n.id, n.recipient_id, n.actor_id, n.kind, n.event_type, n.title,
            n.description, n.target_type, n.target_id, n.request_id,
            n.metadata_json, n.is_read, n.created_at,
            ar.status AS request_status,
            ar.reason AS request_reason,
            ar.requested_role AS requested_role,
            ar.granted_role AS granted_role,
            u.username AS actor_name
        FROM user_notifications n
        LEFT JOIN access_requests ar ON ar.id = n.request_id
        LEFT JOIN users u ON u.id = n.actor_id
        WHERE n.recipient_id = %s
        ORDER BY n.created_at DESC
        LIMIT %s
        """,
        (str(user_id), limit),
    )

    items: List[Dict[str, Any]] = []
    unread_count = 0
    for r in rows or []:
        is_read = bool(r.get("is_read"))
        if not is_read:
            unread_count += 1
        meta = r.get("metadata_json")
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}
        items.append(
            {
                "id": r["id"],
                "recipient_id": r["recipient_id"],
                "actor_id": r.get("actor_id"),
                "actor_name": r.get("actor_name"),
                "kind": r.get("kind") or "info",
                "event_type": r["event_type"],
                "title": r["title"],
                "description": r.get("description"),
                "target_type": r.get("target_type"),
                "target_id": r.get("target_id"),
                "request_id": r.get("request_id"),
                "request_status": r.get("request_status"),
                "request_reason": r.get("request_reason"),
                "requested_role": r.get("requested_role"),
                "granted_role": r.get("granted_role"),
                "metadata": meta if isinstance(meta, dict) else {},
                "is_read": is_read,
                "created_at": r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else str(r.get("created_at") or ""),
            }
        )
    return {"notifications": items, "unread_count": unread_count}


def mark_read(user_id: str, notification_id: Optional[str] = None) -> None:
    ensure_user_notification_tables()
    if notification_id:
        pg_service.execute(
            "UPDATE user_notifications SET is_read = true WHERE id = %s AND recipient_id = %s",
            (notification_id, str(user_id)),
        )
    else:
        pg_service.execute(
            "UPDATE user_notifications SET is_read = true WHERE recipient_id = %s AND is_read = false",
            (str(user_id),),
        )


def delete_notification(user_id: str, notification_id: Optional[str] = None) -> None:
    ensure_user_notification_tables()
    if notification_id:
        pg_service.execute(
            "DELETE FROM user_notifications WHERE id = %s AND recipient_id = %s",
            (notification_id, str(user_id)),
        )
    else:
        pg_service.execute(
            "DELETE FROM user_notifications WHERE recipient_id = %s",
            (str(user_id),),
        )


def notify_user(user_id: str, job_id: str, status: str, message: str) -> None:
    """Backward-compatible wrapper that persists and pushes a job notification."""
    kind = "error" if status == "failed" else "success" if status == "completed" else "info"
    create_notification(
        user_id,
        kind=kind,
        event_type=f"job_{status}",
        title=message,
        target_id=job_id,
    )
