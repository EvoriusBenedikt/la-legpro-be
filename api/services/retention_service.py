"""Configurable data retention & security posture inspection (Case 24)."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any

from services import pg_service
from services.db_service import log_audit
from services.llm_client import (
    get_allowed_hosts,
    is_no_training_mode,
    is_tls_verify_enabled,
)

logger = logging.getLogger(__name__)


def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, str(default))))
    except (TypeError, ValueError):
        return default


def run_retention_sweep(actor_user_id: str = "system") -> dict[str, Any]:
    """Purge expired chat attachments, old metrics, and mark expired access grants."""
    attach_days = _int_env("RETENTION_CHAT_ATTACHMENTS_DAYS", 30)
    metrics_days = _int_env("RETENTION_METRICS_DAYS", 90)

    deleted_attachments = 0
    deleted_files = 0
    deleted_metrics = 0
    expired_grants = 0

    # 1. Expired chat attachments + chunks + disk files
    try:
        rows = pg_service.query(
            "SELECT id, file_path FROM chat_attachments "
            "WHERE created_at < NOW() - make_interval(days => %s)",
            (attach_days,),
        )
        attach_ids = [r["id"] for r in rows if r.get("id") is not None]
        if attach_ids:
            pg_service.execute(
                "DELETE FROM chat_attachment_chunks WHERE attachment_id = ANY(%s)",
                (attach_ids,),
            )
            pg_service.execute(
                "DELETE FROM chat_attachments WHERE id = ANY(%s)",
                (attach_ids,),
            )
            deleted_attachments = len(attach_ids)
            for r in rows:
                fp = r.get("file_path")
                if fp and os.path.isfile(fp):
                    try:
                        os.remove(fp)
                        deleted_files += 1
                    except OSError as exc:
                        logger.warning("Failed to remove expired attachment %s: %s", fp, exc)
    except Exception as exc:
        logger.warning("Retention sweep chat_attachments skipped/failed: %s", exc)

    # 2. Old system_metrics & llm_metrics
    for table in ("system_metrics", "llm_metrics"):
        try:
            cur = pg_service.execute(
                f"DELETE FROM {table} WHERE created_at < NOW() - make_interval(days => %s)",
                (metrics_days,),
            )
            deleted_metrics += int(getattr(cur, "rowcount", 0) or 0)
        except Exception as exc:
            logger.warning("Retention sweep %s skipped/failed: %s", table, exc)

    # 3. Expire access_grants past expires_at
    try:
        cur = pg_service.execute(
            "UPDATE access_grants SET revoked_at = NOW() "
            "WHERE revoked_at IS NULL AND expires_at IS NOT NULL AND expires_at < NOW()"
        )
        expired_grants = int(getattr(cur, "rowcount", 0) or 0)
    except Exception as exc:
        logger.warning("Retention sweep access_grants skipped/failed: %s", exc)

    summary = {
        "ran_at": datetime.now(timezone.utc).isoformat(),
        "retention_chat_attachments_days": attach_days,
        "retention_metrics_days": metrics_days,
        "deleted_attachments": deleted_attachments,
        "deleted_files": deleted_files,
        "deleted_metrics": deleted_metrics,
        "expired_grants": expired_grants,
    }
    try:
        log_audit(
            user_id=actor_user_id,
            action_type="RETENTION_SWEEP",
            resource_id="system",
            details=str(summary),
        )
    except Exception:
        pass
    return summary


def get_security_posture() -> dict[str, Any]:
    """Return non-secret security & deployment compliance posture flags."""
    allowed_hosts = get_allowed_hosts()
    db_ssl_mode = os.getenv("PGSSLMODE", os.getenv("DB_SSL_MODE", "prefer"))
    docs_disabled = os.getenv("DISABLE_OPENAPI_DOCS", "false").strip().lower() in ("1", "true", "yes")
    return {
        "tls_verify_enabled": is_tls_verify_enabled(),
        "ca_bundle_configured": bool(os.getenv("LLM_CA_BUNDLE", "").strip()),
        "egress_allowlist_configured": len(allowed_hosts) > 0,
        "egress_allowed_hosts_count": len(allowed_hosts),
        "no_training_mode": is_no_training_mode(),
        "retention_days": {
            "chat_attachments": _int_env("RETENTION_CHAT_ATTACHMENTS_DAYS", 30),
            "metrics": _int_env("RETENTION_METRICS_DAYS", 90),
        },
        "db_ssl_mode": db_ssl_mode,
        "docs_disabled": docs_disabled,
    }
