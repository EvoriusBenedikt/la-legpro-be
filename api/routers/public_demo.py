"""Public demo request endpoint with Pydantic validation, honeypot, and IP rate limit."""

from __future__ import annotations

import time
import uuid
from typing import Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from services import pg_service

router = APIRouter(prefix="/api/public", tags=["public"])

_TABLE_ENSURED = False
_RATE_WINDOW_SEC = 3600
_RATE_LIMIT = 5
_ip_hits: Dict[str, List[float]] = {}


def _ensure_table() -> None:
    global _TABLE_ENSURED
    if _TABLE_ENSURED:
        return
    try:
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS demo_requests (
                id          TEXT PRIMARY KEY,
                full_name   TEXT NOT NULL,
                work_email  TEXT NOT NULL,
                company     TEXT NOT NULL,
                team_size   TEXT NOT NULL,
                ip_address  TEXT,
                created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            );
            CREATE INDEX IF NOT EXISTS idx_demo_requests_created_at
                ON demo_requests (created_at DESC);
            """
        )
        _TABLE_ENSURED = True
    except Exception as e:
        print(f"[PublicDemo] Table initialization warning: {e}")


class DemoRequestPayload(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=160)
    work_email: EmailStr
    company: str = Field(..., min_length=1, max_length=200)
    team_size: str = Field(default="11–50", max_length=32)
    website: Optional[str] = Field(default="", max_length=200)


@router.post("/demo-request", status_code=201)
def submit_demo_request(payload: DemoRequestPayload, request: Request):
    """Store a public demo lead with honeypot and 5/hour/IP rate limiting."""
    # Honeypot: silently accept bot submissions without persisting
    if (payload.website or "").strip():
        return {"status": "ok"}

    client_ip = (
        request.headers.get("x-forwarded-for", "").split(",")[0].strip()
        or (request.client.host if request.client else "unknown")
    )
    now = time.time()
    recent = [ts for ts in _ip_hits.get(client_ip, []) if now - ts < _RATE_WINDOW_SEC]
    if len(recent) >= _RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Terlalu banyak permintaan demo. Silakan coba lagi nanti.",
        )
    recent.append(now)
    _ip_hits[client_ip] = recent

    _ensure_table()
    req_id = f"demo-{uuid.uuid4().hex[:12]}"
    pg_service.execute(
        """
        INSERT INTO demo_requests (id, full_name, work_email, company, team_size, ip_address)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            req_id,
            payload.full_name.strip(),
            str(payload.work_email).strip().lower(),
            payload.company.strip(),
            payload.team_size.strip() or "11–50",
            client_ip[:64],
        ),
    )
    return {"status": "ok", "id": req_id}
