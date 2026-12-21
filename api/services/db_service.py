"""Metadata database bootstrap & audit logging.

Moved from api/main.py during the Phase 2 refactor. main.py still calls
init_main_db() at import time, in the same position as before (after router
imports, before router mounts).

Migration M3 (cutover): the SQLite DDL this module used to own now lives in
migrations/001-004 -- applied by the postgres container's
docker-entrypoint-initdb.d on fresh volumes, and by the M2/M5 migration
tooling on existing ones. init_main_db() is reduced to a startup
connectivity check plus the idempotent default-taxonomy seed, and audit
logging goes through services.pg_service.
"""
import os
from typing import Optional

from services import pg_service

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# FR-29: default document taxonomy (seeded only when the table is empty)
DEFAULT_TAXONOMY = [
    "Peraturan Pemerintah",
    "Undang-Undang",
    "Peraturan OJK",
    "Surat Edaran OJK",
    "Dokumen Internal",
    "Peraturan Menteri",
    "Regulasi Custom",
]


# Auto-discover numbered SQL migrations >= 052 on startup (tracked in
# schema_migrations so each file runs exactly once across restarts/replicas).
_MIN_STARTUP_MIGRATION = 52
_MIGRATION_LOCK_KEY = 731904258


def _discover_startup_migrations(migrations_dir: str) -> list[str]:
    files: list[tuple[int, str]] = []
    for name in os.listdir(migrations_dir):
        if not name.endswith(".sql"):
            continue
        prefix = name.split("_", 1)[0]
        if prefix.isdigit() and int(prefix) >= _MIN_STARTUP_MIGRATION:
            files.append((int(prefix), name))
    files.sort(key=lambda item: (item[0], item[1]))
    return [name for _, name in files]


def _apply_startup_migrations() -> None:
    """Apply pending SQL migrations (>= 052) in order, exactly once."""
    migrations_dir = os.path.join(BASE_DIR, "migrations")
    if not os.path.isdir(migrations_dir):
        print(f"Warning: migrations directory not found at {migrations_dir}")
        return

    candidates = _discover_startup_migrations(migrations_dir)
    if not candidates:
        return

    with pg_service.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK_KEY,))
        try:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        CREATE TABLE IF NOT EXISTS schema_migrations (
                            name       TEXT PRIMARY KEY,
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                        )
                        """
                    )
                    cur.execute("SELECT name FROM schema_migrations")
                    applied = {row["name"] for row in cur.fetchall()}

            for filename in candidates:
                if filename in applied:
                    continue
                path = os.path.join(migrations_dir, filename)
                if not os.path.isfile(path):
                    continue
                with open(path, "r", encoding="utf-8") as fh:
                    sql = fh.read()
                print(f"Applying startup migration: {filename}")
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(sql)
                        cur.execute(
                            "INSERT INTO schema_migrations (name) VALUES (%s) "
                            "ON CONFLICT (name) DO NOTHING",
                            (filename,),
                        )
                print(f"Applied startup migration: {filename}")
        finally:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK_KEY,))


# ── Init DB for metadata ────────────────────────────────────────────────────
def init_main_db():
    """Verify PostgreSQL is reachable and seed the default taxonomy if empty.

    Raises RuntimeError when the database cannot be reached: the compose
    stack starts the backend only after postgres reports healthy, so a
    failure here means the deployment is broken and must not limp on.
    """
    try:
        row = pg_service.query_one("SELECT version() AS v")
    except Exception as e:
        raise RuntimeError(
            f"Cannot reach PostgreSQL at startup ({e}). "
            "Check DATABASE_URL and that the postgres service is healthy."
        ) from e
    print(f"PostgreSQL ready: {row['v'].split(',')[0]}")

    # Seed default taxonomy if empty
    if pg_service.query_one("SELECT 1 FROM document_taxonomy LIMIT 1") is None:
        for name in DEFAULT_TAXONOMY:
            pg_service.execute(
                "INSERT INTO document_taxonomy (name) VALUES (%s) "
                "ON CONFLICT (name) DO NOTHING",
                (name,),
            )

    # Ensure review_status column on compliance_history exists (Migration 022)
    try:
        pg_service.execute("ALTER TABLE compliance_history ADD COLUMN IF NOT EXISTS review_status VARCHAR(32) NOT NULL DEFAULT 'draft'")
        pg_service.execute("CREATE INDEX IF NOT EXISTS idx_compliance_history_review_status ON compliance_history (review_status)")
    except Exception as e:
        print(f"Warning: review_status schema ensure: {e}")

    # Ensure contract_summary_reports table exists (Migration 042)
    try:
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS contract_summary_reports (
                id               TEXT PRIMARY KEY,
                report_id        TEXT NOT NULL,
                document_id      TEXT NOT NULL REFERENCES compliance_history(id) ON DELETE CASCADE,
                analysis_version TEXT NOT NULL,
                language         TEXT NOT NULL CHECK (language IN ('id', 'en')),
                status           TEXT NOT NULL DEFAULT 'generating' CHECK (status IN ('generating', 'ready', 'failed')),
                payload_json     JSONB,
                pdf_object_key   TEXT,
                error_message    TEXT,
                created_by       TEXT,
                created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
                updated_at       TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        pg_service.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_summary_report_cache "
            "ON contract_summary_reports (document_id, analysis_version, language)"
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_summary_reports_report_doc "
            "ON contract_summary_reports (report_id, document_id, created_at DESC)"
        )
        pg_service.execute(
            "ALTER TABLE contract_summary_reports "
            "ADD COLUMN IF NOT EXISTS lp_payload_json JSONB"
        )
    except Exception as e:
        print(f"Warning: contract_summary_reports schema ensure: {e}")

    # Ensure ai_qa_audit_logs table exists (Migration 044)
    try:
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS ai_qa_audit_logs (
                id                BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
                user_id           TEXT NOT NULL,
                username_snapshot TEXT NOT NULL DEFAULT '',
                flow_type         TEXT NOT NULL,
                session_id        TEXT,
                chat_message_id   BIGINT,
                workspace_id      TEXT,
                report_id         TEXT,
                doc_id            TEXT,
                question_text     TEXT NOT NULL DEFAULT '',
                answer_text       TEXT NOT NULL DEFAULT '',
                sources_json      JSONB,
                model_name        TEXT,
                tokens_used       INTEGER,
                latency_ms        INTEGER,
                feedback          TEXT CHECK (feedback IN ('up', 'down')),
                feedback_note     TEXT,
                feedback_at       TIMESTAMPTZ,
                feedback_user_id  TEXT
            )
            """
        )
        pg_service.execute(
            "ALTER TABLE ai_qa_audit_logs ADD COLUMN IF NOT EXISTS feedback_note TEXT"
        )
        pg_service.execute(
            "ALTER TABLE ai_qa_audit_logs ADD COLUMN IF NOT EXISTS primary_topic TEXT"
        )
        pg_service.execute(
            "ALTER TABLE ai_qa_audit_logs ADD COLUMN IF NOT EXISTS secondary_topics JSONB"
        )
        pg_service.execute(
            "ALTER TABLE ai_qa_audit_logs ADD COLUMN IF NOT EXISTS topic_source TEXT"
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_primary_topic "
            "ON ai_qa_audit_logs (primary_topic)"
        )
        pg_service.execute(
            """
            CREATE TABLE IF NOT EXISTS qa_topics (
                id                    BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                slug                  TEXT UNIQUE NOT NULL,
                name                  TEXT UNIQUE NOT NULL,
                description           TEXT NOT NULL DEFAULT '',
                keywords              TEXT[] NOT NULL DEFAULT '{}',
                retrieval_boost_terms TEXT[] NOT NULL DEFAULT '{}',
                color_tone            TEXT NOT NULL DEFAULT 'indigo',
                is_active             BOOLEAN NOT NULL DEFAULT TRUE,
                created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_created_at "
            "ON ai_qa_audit_logs (created_at DESC, id DESC)"
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_user_id "
            "ON ai_qa_audit_logs (user_id)"
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_flow_type "
            "ON ai_qa_audit_logs (flow_type)"
        )
        pg_service.execute(
            "CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_feedback "
            "ON ai_qa_audit_logs (feedback)"
        )
    except Exception as e:
        print(f"Warning: ai_qa_audit_logs schema ensure: {e}")

    # Apply pending numbered SQL migrations (>= 052) tracked in schema_migrations
    try:
        _apply_startup_migrations()
    except Exception as e:
        print(f"Warning: startup migrations failed: {e}")


def log_audit(
    user_id: str,
    action_type: str,
    resource_id: str = "",
    details: str = "",
    company_id: Optional[str] = None,
):
    try:
        resolved_company_id = company_id or None
        if resolved_company_id is None and user_id:
            try:
                user_row = pg_service.query_one(
                    "SELECT company_id FROM users WHERE id = %s",
                    (user_id,),
                )
                if user_row:
                    resolved_company_id = user_row.get("company_id") or None
            except Exception:
                resolved_company_id = None
        pg_service.execute(
            "INSERT INTO audit_logs (user_id, action_type, resource_id, details, company_id) "
            "VALUES (%s, %s, %s, %s, %s)",
            (user_id, action_type, resource_id, details, resolved_company_id),
        )
    except Exception as e:
        print(f"Failed to write audit log: {e}")


# ── Upload history (2026-09-30, migration 006) ─────────────────────────────
# Durable trail for the "Riwayat Unggahan" tab: one row per /api/upload,
# updated in place as the doc moves through scan → gate → ingest/confirm/
# reject. Both helpers swallow errors — history is an audit convenience and
# must never break the upload pipeline.

def log_upload_intake(doc_id: str, filename: str, judul: str, user: dict):
    try:
        pg_service.execute(
            "INSERT INTO upload_history "
            "(doc_id, filename, judul, uploaded_by, uploaded_by_name) "
            "VALUES (%s, %s, %s, %s, %s)",
            (doc_id, filename, judul,
             str(user.get("id", "")), user.get("username", "")),
        )
    except Exception as e:
        print(f"Failed to write upload history intake: {e}")


def record_upload_event(doc_id: str, outcome: str, ai: dict = None,
                        final_klasifikasi: str = None, final_jenis: str = None,
                        resolver: dict = None, detail: str = None):
    """Update the doc's upload_history row with a pipeline transition.

    outcome: awaiting_approval | auto_approved | confirmed | rejected |
    failed_duplicate | failed_error | deleted. resolved_at stamps every
    transition; resolved_by only records human actions (confirm/reject/delete).
    """
    try:
        sets = ["outcome = %s", "resolved_at = NOW()"]
        params = [outcome]
        if ai:
            sets += ["ai_klasifikasi = %s", "ai_jenis = %s",
                     "ai_confidence = %s", "ai_reasoning = %s"]
            params += [ai.get("klasifikasi"), ai.get("jenis"),
                       ai.get("confidence"), ai.get("reasoning")]
        if final_klasifikasi is not None:
            sets.append("final_klasifikasi = %s")
            params.append(final_klasifikasi)
        if final_jenis is not None:
            sets.append("final_jenis = %s")
            params.append(final_jenis)
        if resolver:
            sets += ["resolved_by = %s", "resolved_by_name = %s"]
            params += [str(resolver.get("id", "")), resolver.get("username", "")]
        if detail is not None:
            sets.append("detail = %s")
            params.append(detail[:500])
        params.append(doc_id)
        pg_service.execute(
            f"UPDATE upload_history SET {', '.join(sets)} WHERE doc_id = %s",
            tuple(params))
    except Exception as e:
        print(f"Failed to record upload event ({outcome}) for {doc_id}: {e}")
