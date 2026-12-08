"""Persistence, next-run calculation, and run history for scraper schedules."""
from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from services import pg_service

WIB = timezone(timedelta(hours=7))

VALID_JOB_KEYS = ("delta_poller", "jdih_batch")
VALID_CADENCES = ("hourly", "daily", "weekly")

_DEFAULT_SCHEDULES = {
    "delta_poller": {
        "job_key": "delta_poller",
        "enabled": True,
        "cadence": "daily",
        "day_of_week": 0,
        "run_hour": 2,
        "run_minute": 0,
    },
    "jdih_batch": {
        "job_key": "jdih_batch",
        "enabled": False,
        "cadence": "weekly",
        "day_of_week": 6,
        "run_hour": 3,
        "run_minute": 0,
    },
}

_tables_ensured = False
_ensure_lock = threading.Lock()


def ensure_tables() -> None:
    """Idempotently ensure scraper_schedules and scraper_run_history exist."""
    global _tables_ensured
    if _tables_ensured:
        return
    with _ensure_lock:
        if _tables_ensured:
            return
        with pg_service.get_conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scraper_schedules (
                    job_key TEXT PRIMARY KEY,
                    enabled BOOLEAN NOT NULL DEFAULT TRUE,
                    cadence TEXT NOT NULL DEFAULT 'daily',
                    day_of_week SMALLINT NOT NULL DEFAULT 0,
                    run_hour SMALLINT NOT NULL DEFAULT 2,
                    run_minute SMALLINT NOT NULL DEFAULT 0,
                    last_run_at TIMESTAMPTZ,
                    last_status TEXT,
                    last_error TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    updated_by TEXT
                );
                """
            )
            conn.execute(
                """
                INSERT INTO scraper_schedules (job_key, enabled, cadence, day_of_week, run_hour, run_minute)
                VALUES
                    ('delta_poller', TRUE, 'daily', 0, 2, 0),
                    ('jdih_batch', FALSE, 'weekly', 6, 3, 0)
                ON CONFLICT (job_key) DO NOTHING;
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS scraper_run_history (
                    id TEXT PRIMARY KEY,
                    job_key TEXT NOT NULL,
                    trigger_type TEXT NOT NULL DEFAULT 'manual',
                    triggered_by TEXT,
                    status TEXT NOT NULL DEFAULT 'running',
                    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    finished_at TIMESTAMPTZ,
                    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
                    details_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                    error_message TEXT
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scraper_run_history_started "
                "ON scraper_run_history (started_at DESC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_scraper_run_history_job "
                "ON scraper_run_history (job_key, started_at DESC);"
            )
        _tables_ensured = True


def compute_next_run_at(row: dict[str, Any], now_wib: datetime | None = None) -> str | None:
    """Compute the next scheduled execution timestamp (UTC ISO) from a WIB schedule row."""
    if not row.get("enabled"):
        return None
    now = now_wib or datetime.now(WIB)
    cadence = row.get("cadence") or "daily"
    hour = int(row.get("run_hour") or 0)
    minute = int(row.get("run_minute") or 0)
    dow = int(row.get("day_of_week") or 0)

    if cadence == "hourly":
        candidate = now.replace(minute=minute, second=0, microsecond=0)
        if candidate <= now:
            candidate += timedelta(hours=1)
        return candidate.astimezone(timezone.utc).isoformat()

    if cadence == "weekly":
        days_ahead = (dow - now.weekday()) % 7
        candidate = (now + timedelta(days=days_ahead)).replace(
            hour=hour, minute=minute, second=0, microsecond=0
        )
        if candidate <= now:
            candidate += timedelta(days=7)
        return candidate.astimezone(timezone.utc).isoformat()

    # daily
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc).isoformat()


def _serialize_schedule(row: dict[str, Any]) -> dict[str, Any]:
    last_run_at = row.get("last_run_at")
    updated_at = row.get("updated_at")
    return {
        "job_key": row["job_key"],
        "enabled": bool(row.get("enabled")),
        "cadence": row.get("cadence") or "daily",
        "day_of_week": int(row.get("day_of_week") or 0),
        "run_hour": int(row.get("run_hour") or 0),
        "run_minute": int(row.get("run_minute") or 0),
        "last_run_at": last_run_at.isoformat() if isinstance(last_run_at, datetime) else last_run_at,
        "last_status": row.get("last_status"),
        "last_error": row.get("last_error"),
        "next_run_at": compute_next_run_at(row),
        "updated_at": updated_at.isoformat() if isinstance(updated_at, datetime) else updated_at,
    }


def get_schedules() -> list[dict[str, Any]]:
    """Return both scraper schedules in deterministic order."""
    ensure_tables()
    rows = pg_service.query("SELECT * FROM scraper_schedules")
    by_key = {r["job_key"]: r for r in rows}
    result = []
    for key in VALID_JOB_KEYS:
        row = by_key.get(key) or dict(_DEFAULT_SCHEDULES[key])
        result.append(_serialize_schedule(row))
    return result


def get_schedule(job_key: str) -> dict[str, Any]:
    """Return a single schedule row (serialized)."""
    ensure_tables()
    rows = pg_service.query("SELECT * FROM scraper_schedules WHERE job_key = %s", (job_key,))
    row = rows[0] if rows else dict(_DEFAULT_SCHEDULES[job_key])
    return _serialize_schedule(row)


def update_schedule(
    job_key: str,
    *,
    enabled: bool | None = None,
    cadence: str | None = None,
    day_of_week: int | None = None,
    run_hour: int | None = None,
    run_minute: int | None = None,
    updated_by: str | None = None,
) -> dict[str, Any]:
    """Update a schedule configuration and return the updated record."""
    if job_key not in VALID_JOB_KEYS:
        raise ValueError(f"Unknown job_key: {job_key}")
    if cadence is not None and cadence not in VALID_CADENCES:
        raise ValueError(f"Invalid cadence: {cadence}")
    if job_key == "jdih_batch" and cadence == "hourly":
        raise ValueError("JDIH batch runner cannot be scheduled hourly")

    ensure_tables()
    updates = ["updated_at = NOW()", "updated_by = %s"]
    params: list[Any] = [updated_by]

    if enabled is not None:
        updates.append("enabled = %s")
        params.append(bool(enabled))
    if cadence is not None:
        updates.append("cadence = %s")
        params.append(cadence)
    if day_of_week is not None:
        updates.append("day_of_week = %s")
        params.append(int(day_of_week))
    if run_hour is not None:
        updates.append("run_hour = %s")
        params.append(int(run_hour))
    if run_minute is not None:
        updates.append("run_minute = %s")
        params.append(int(run_minute))

    params.append(job_key)
    pg_service.execute(
        f"UPDATE scraper_schedules SET {', '.join(updates)} WHERE job_key = %s",
        tuple(params),
    )
    return get_schedule(job_key)


def is_schedule_due(schedule: dict[str, Any], now_wib: datetime | None = None) -> bool:
    """Return True if an enabled schedule should run in the current WIB minute."""
    if not schedule.get("enabled"):
        return False
    now = now_wib or datetime.now(WIB)
    cadence = schedule.get("cadence") or "daily"
    hour = int(schedule.get("run_hour") or 0)
    minute = int(schedule.get("run_minute") or 0)
    dow = int(schedule.get("day_of_week") or 0)

    last_run_raw = schedule.get("last_run_at")
    last_wib: datetime | None = None
    if isinstance(last_run_raw, str) and last_run_raw:
        try:
            last_wib = datetime.fromisoformat(last_run_raw).astimezone(WIB)
        except ValueError:
            last_wib = None
    elif isinstance(last_run_raw, datetime):
        last_wib = last_run_raw.astimezone(WIB)

    if cadence == "hourly":
        if now.minute != minute:
            return False
        if last_wib and last_wib.strftime("%Y-%m-%d %H") == now.strftime("%Y-%m-%d %H"):
            return False
        return True

    if now.hour != hour or now.minute != minute:
        return False
    if cadence == "weekly" and now.weekday() != dow:
        return False
    if last_wib and last_wib.date() == now.date():
        return False
    return True


def record_run_start(job_key: str, trigger_type: str = "manual", triggered_by: str | None = None) -> str:
    """Insert a running entry into scraper_run_history and return its id."""
    ensure_tables()
    run_id = f"run_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
    pg_service.execute(
        "INSERT INTO scraper_run_history (id, job_key, trigger_type, triggered_by, status) "
        "VALUES (%s, %s, %s, %s, 'running')",
        (run_id, job_key, trigger_type, triggered_by),
    )
    if job_key in VALID_JOB_KEYS:
        pg_service.execute(
            "UPDATE scraper_schedules SET last_status = 'running', last_error = NULL WHERE job_key = %s",
            (job_key,),
        )
    return run_id


def record_run_finish(
    run_id: str,
    job_key: str,
    status: str,
    *,
    summary: dict[str, Any] | None = None,
    details: list[dict[str, Any]] | None = None,
    error_message: str | None = None,
) -> None:
    """Finalize a run history record and update schedule status if applicable."""
    ensure_tables()
    pg_service.execute(
        "UPDATE scraper_run_history "
        "SET status = %s, finished_at = NOW(), summary_json = %s::jsonb, "
        "details_json = %s::jsonb, error_message = %s "
        "WHERE id = %s",
        (
            status,
            json.dumps(summary or {}),
            json.dumps(details or []),
            error_message,
            run_id,
        ),
    )
    if job_key in VALID_JOB_KEYS:
        pg_service.execute(
            "UPDATE scraper_schedules "
            "SET last_run_at = NOW(), last_status = %s, last_error = %s "
            "WHERE job_key = %s",
            (status, error_message, job_key),
        )


def list_run_history(limit: int = 20, job_key: str | None = None) -> list[dict[str, Any]]:
    """Return recent scraper runs ordered newest first."""
    ensure_tables()
    safe_limit = max(1, min(int(limit), 100))
    if job_key:
        rows = pg_service.query(
            "SELECT * FROM scraper_run_history WHERE job_key = %s ORDER BY started_at DESC LIMIT %s",
            (job_key, safe_limit),
        )
    else:
        rows = pg_service.query(
            "SELECT * FROM scraper_run_history ORDER BY started_at DESC LIMIT %s",
            (safe_limit,),
        )
    items = []
    for r in rows:
        started = r.get("started_at")
        finished = r.get("finished_at")
        items.append({
            "id": r["id"],
            "job_key": r["job_key"],
            "trigger_type": r["trigger_type"],
            "triggered_by": r.get("triggered_by"),
            "status": r["status"],
            "started_at": started.isoformat() if isinstance(started, datetime) else started,
            "finished_at": finished.isoformat() if isinstance(finished, datetime) else finished,
            "summary": r.get("summary_json") or {},
            "details": r.get("details_json") or [],
            "error_message": r.get("error_message"),
        })
    return items
