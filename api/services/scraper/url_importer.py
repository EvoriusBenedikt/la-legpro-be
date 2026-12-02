"""Strictly workspace-scoped Reference Base URL importer (async 202 + quotas + dedup)."""
from __future__ import annotations

import concurrent.futures
import os
import urllib.parse
import uuid
from typing import Optional

from services import pg_service
from services.db_service import log_audit
from services.embed_service import embed_documents
from services.safe_fetcher import SafeFetchError, safe_stream_fetch, sanitize_and_normalize_url
from services.url_extractor import UrlExtractionError, extract_url_payload

WORKSPACE_URL_CAP = 10
DAILY_USER_URL_CAP = 20

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_URL_REFS_DIR = os.path.join(_BASE_DIR, "data", "pdfs", "url_refs")
_URL_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="ref-url-importer",
)


class UnsafeUrlError(SafeFetchError):
    """Alias for backwards-compatibility with callers catching UnsafeUrlError."""


class QuotaExceededError(ValueError):
    """Raised when workspace (10) or daily user (20/24h) URL quota is exceeded."""


class DuplicateReferenceError(ValueError):
    """Raised when URL or SHA-256 already exists in the workspace Reference Base."""


def reap_stale_url_imports() -> int:
    """Mark orphaned fetching/extracting rows older than 5 minutes as failed."""
    try:
        rows = pg_service.query(
            """
            UPDATE workspace_references
            SET status = 'failed',
                error_message = 'Import interrupted â€” please retry',
                updated_at = NOW()
            WHERE source_type = 'url'
              AND status IN ('fetching', 'extracting')
              AND updated_at < NOW() - INTERVAL '5 minutes'
            RETURNING id
            """
        )
        return len(rows)
    except Exception:
        return 0


def get_workspace_url_quota(report_id: str) -> dict:
    """Return active/in-flight URL reference count vs WORKSPACE_URL_CAP."""
    reap_stale_url_imports()
    try:
        row = pg_service.query_one(
            """
            SELECT COUNT(*) AS cnt
            FROM workspace_references
            WHERE report_id = %s
              AND source_type = 'url'
              AND status IN ('fetching', 'extracting', 'active')
            """,
            (report_id,),
        )
        used = int((row or {}).get("cnt") or 0)
    except Exception:
        used = 0
    return {"used": used, "limit": WORKSPACE_URL_CAP}


def _check_quotas_and_dedup(report_id: str, user_id: str, url_hash: str) -> int:
    ws_row = pg_service.query_one(
        """
        SELECT COUNT(*) AS cnt
        FROM workspace_references
        WHERE report_id = %s
          AND source_type = 'url'
          AND status IN ('fetching', 'extracting', 'active')
        """,
        (report_id,),
    )
    ws_used = int((ws_row or {}).get("cnt") or 0)
    if ws_used >= WORKSPACE_URL_CAP:
        raise QuotaExceededError(
            f"Workspace limit of {WORKSPACE_URL_CAP} URL references reached. Remove an old one first."
        )

    day_row = pg_service.query_one(
        """
        SELECT COUNT(*) AS cnt
        FROM audit_logs
        WHERE user_id = %s
          AND action_type = 'reference_url_import'
          AND "timestamp" >= NOW() - INTERVAL '24 hours'
        """,
        (str(user_id),),
    )
    day_used = int((day_row or {}).get("cnt") or 0)
    if day_used >= DAILY_USER_URL_CAP:
        raise QuotaExceededError(
            f"Daily URL import limit ({DAILY_USER_URL_CAP}/day) reached. Try again tomorrow."
        )

    dup = pg_service.query_one(
        """
        SELECT id
        FROM workspace_references
        WHERE report_id = %s
          AND normalized_url_hash = %s
          AND status IN ('fetching', 'extracting', 'active')
        LIMIT 1
        """,
        (report_id, url_hash),
    )
    if dup:
        raise DuplicateReferenceError("This URL is already in this workspace's Reference Base.")

    return ws_used


def _mark_failed(ref_id: str, user_id: str, report_id: str, sanitized_url: str, outcome: str, message: str) -> None:
    pg_service.execute(
        """
        UPDATE workspace_references
        SET status = 'failed',
            error_message = %s,
            updated_at = NOW()
        WHERE id = %s
        """,
        ((message or "Import failed")[:400], ref_id),
    )
    log_audit(str(user_id), "reference_url_import_result", report_id, f"outcome={outcome} url={sanitized_url}")


def _run_url_import_job(
    ref_id: str,
    upload_id: str,
    report_id: str,
    user_id: str,
    fetch_url: str,
    sanitized_url: str,
) -> None:
    tmp_path: Optional[str] = None
    try:
        fetched = safe_stream_fetch(fetch_url, dest_dir=_URL_REFS_DIR)
        tmp_path = fetched["local_path"]
        file_sha256 = fetched["file_sha256"]
        final_sanitized = fetched["final_sanitized_url"]

        # Content SHA-256 dedup within this workspace
        dup_sha = pg_service.query_one(
            """
            SELECT id
            FROM workspace_references
            WHERE report_id = %s
              AND file_sha256 = %s
              AND status = 'active'
              AND id <> %s
            LIMIT 1
            """,
            (report_id, file_sha256, ref_id),
        )
        if dup_sha:
            if tmp_path and os.path.exists(tmp_path):
                os.remove(tmp_path)
            _mark_failed(
                ref_id,
                user_id,
                report_id,
                final_sanitized,
                "duplicate",
                "An identical document is already in this workspace.",
            )
            return

        pg_service.execute(
            """
            UPDATE workspace_references
            SET status = 'extracting',
                file_sha256 = %s,
                source_url_sanitized = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (file_sha256, final_sanitized, ref_id),
        )

        text, title, fmt = extract_url_payload(tmp_path, fetched["final_url"], fetched["content_type"])

        import sys

        parser_dir = os.path.join(_BASE_DIR, "parser")
        if parser_dir not in sys.path:
            sys.path.insert(0, parser_dir)
        from pdf_parser import LegalChunker

        chunker = LegalChunker()
        chunks = chunker.chunk_document(
            text,
            {
                "filename": title,
                "judul": title,
                "nomor": title,
                "jenis": "Dokumen Internal",
                "sektor": "Internal",
                "status": "Internal",
            },
        )
        if not chunks:
            raise UrlExtractionError("Could not segment fetched content into clauses.", outcome="rejected_too_short")

        embeddings = embed_documents([c["text"] for c in chunks])
        with pg_service.get_conn() as conn:
            with conn.transaction():
                for i, (chunk_data, emb) in enumerate(zip(chunks, embeddings)):
                    cid = f"internal_{upload_id}_{i}"
                    conn.execute(
                        "INSERT INTO chunks (id, doc_id, text, window_context, domain, jenis, "
                        "judul, nomor, sektor, status, filename, doc_category, visibility, "
                        "user_id, report_id, embedding, sparse_legacy) "
                        "VALUES (%s, NULL, %s, %s, 'INTERNAL', 'Dokumen Internal', %s, %s, 'Internal', "
                        "'Internal', %s, 'url_import', 'private', %s, %s, %s::halfvec, FALSE)",
                        (
                            cid,
                            chunk_data["text"],
                            chunk_data["metadata"].get("window_context"),
                            title,
                            title,
                            title,
                            str(user_id),
                            report_id,
                            emb,
                        ),
                    )
                conn.execute(
                    """
                    UPDATE workspace_references
                    SET status = 'active',
                        title = %s,
                        local_path = %s,
                        source_url = %s,
                        source_url_sanitized = %s,
                        portal_label = %s,
                        legal_status_snapshot = 'Internal Â· URL',
                        error_message = NULL,
                        fetched_at = NOW(),
                        last_verified_at = NOW(),
                        updated_at = NOW()
                    WHERE id = %s
                    """,
                    (
                        title,
                        tmp_path,
                        final_sanitized,
                        final_sanitized,
                        urllib.parse.urlsplit(final_sanitized).hostname or "URL",
                        ref_id,
                    ),
                )

        log_audit(str(user_id), "reference_url_import_result", report_id, f"outcome=indexed fmt={fmt} url={final_sanitized}")
    except (SafeFetchError, UrlExtractionError) as e:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        _mark_failed(ref_id, user_id, report_id, sanitized_url, e.outcome, str(e))
    except Exception as e:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)
        _mark_failed(ref_id, user_id, report_id, sanitized_url, "failed_internal", str(e))


def enqueue_workspace_url_import(report_id: str, user_id: str, raw_url: str) -> dict:
    """Validate URL, enforce quotas & dedup, create fetching row, and return 202 payload."""
    fetch_url, sanitized_url, url_hash = sanitize_and_normalize_url(raw_url)
    reap_stale_url_imports()

    try:
        ws_used = _check_quotas_and_dedup(report_id, user_id, url_hash)
    except QuotaExceededError:
        log_audit(str(user_id), "reference_url_import_quota", report_id, f"outcome=quota_exceeded url={sanitized_url}")
        raise

    ref_id = uuid.uuid4().hex
    upload_id = str(uuid.uuid4())[:8]
    host_label = urllib.parse.urlsplit(sanitized_url).hostname or "URL"

    pg_service.execute(
        """
        INSERT INTO workspace_references
            (id, report_id, user_id, source_type, upload_id, title, source_url, source_url_sanitized,
             normalized_url_hash, portal_label, legal_status_snapshot, status)
        VALUES (%s, %s, %s, 'url', %s, %s, %s, %s, %s, %s, 'Internal Â· URL', 'fetching')
        """,
        (ref_id, report_id, str(user_id), upload_id, sanitized_url[:180], sanitized_url, sanitized_url, url_hash, host_label),
    )
    log_audit(str(user_id), "reference_url_import", report_id, f"status=fetching url={sanitized_url}")

    _URL_EXECUTOR.submit(_run_url_import_job, ref_id, upload_id, report_id, str(user_id), fetch_url, sanitized_url)

    return {
        "reference_id": ref_id,
        "upload_id": upload_id,
        "source_ref": f"internal:{upload_id}",
        "source_type": "url",
        "status": "fetching",
        "source_url_sanitized": sanitized_url,
        "quota_used": ws_used + 1,
        "quota_limit": WORKSPACE_URL_CAP,
    }


def delete_workspace_reference(report_id: str, upload_id: str, user_id: str) -> bool:
    """Atomically delete chunks, local snapshot file, and workspace_references row."""
    clean_uid = upload_id.lower()
    like_pattern = f"internal_{clean_uid}_%"
    local_paths: list[str] = []

    with pg_service.get_conn() as conn:
        with conn.transaction():
            rows = conn.execute(
                "SELECT id, local_path FROM workspace_references WHERE report_id = %s AND upload_id = %s AND user_id = %s",
                (report_id, clean_uid, str(user_id)),
            ).fetchall()
            for r in rows:
                if r.get("local_path"):
                    local_paths.append(r["local_path"])
            conn.execute(
                "DELETE FROM chunks WHERE visibility = 'private' AND user_id = %s AND report_id = %s AND id LIKE %s",
                (str(user_id), report_id, like_pattern),
            )
            conn.execute(
                "DELETE FROM rag_source_exclusions WHERE user_id = %s AND source_ref = %s",
                (str(user_id), f"internal:{clean_uid}"),
            )
            conn.execute(
                "DELETE FROM workspace_references WHERE report_id = %s AND upload_id = %s AND user_id = %s",
                (report_id, clean_uid, str(user_id)),
            )

    for lp in local_paths:
        try:
            if lp and os.path.exists(lp):
                os.remove(lp)
        except Exception:
            pass
    committed_dir = os.path.join(_BASE_DIR, "data", "pdfs", "url_refs", "committed", clean_uid)
    if os.path.isdir(committed_dir):
        import shutil

        shutil.rmtree(committed_dir, ignore_errors=True)
    return True


def import_catalog_regulation_to_workspace(
    report_id: str,
    user_id: str,
    regulation_id: int,
) -> dict:
    """Attach an existing catalog regulation to a workspace; bump priority if not yet indexed."""
    reg = pg_service.query_one(
        """
        SELECT id, canonical_key, jenis, nomor, tahun,
               COALESCE(NULLIF(tentang, ''), judul, nomor) AS title,
               COALESCE(legal_status, 'berlaku') AS legal_status,
               source_portals, source_urls,
               EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = regulations.id::text LIMIT 1) AS has_chunks
        FROM regulations
        WHERE id = %s
        """,
        (regulation_id,),
    )
    if not reg:
        raise ValueError("Regulation not found.")

    portals = reg.get("source_portals") or []
    portal_label = portals[0] if isinstance(portals, list) and portals else "Catalog"
    urls = reg.get("source_urls") or {}
    source_url = next(iter(urls.values()), "") if isinstance(urls, dict) and urls else ""

    sync_status = "ready"
    queue_id: Optional[str] = None
    if not reg.get("has_chunks"):
        sync_status = "syncing"
        qrow = pg_service.query_one(
            "SELECT id FROM scraper_crawl_queue WHERE canonical_key = %s LIMIT 1",
            (reg.get("canonical_key"),),
        )
        if qrow:
            queue_id = qrow["id"]
            pg_service.execute(
                "UPDATE scraper_crawl_queue SET priority = 10, hydration_status = 'queued', next_retry_at = NULL, updated_at = NOW() WHERE id = %s",
                (queue_id,),
            )

    ref_id = uuid.uuid4().hex
    pg_service.execute(
        """
        INSERT INTO workspace_references
            (id, report_id, user_id, source_type, regulation_id, queue_id, title, source_url, portal_label, legal_status_snapshot, status, last_verified_at)
        VALUES (%s, %s, %s, 'catalog_regulation', %s, %s, %s, %s, %s, %s, 'active', NOW())
        """,
        (
            ref_id,
            report_id,
            str(user_id),
            regulation_id,
            queue_id,
            reg.get("title"),
            source_url,
            portal_label,
            reg.get("legal_status"),
        ),
    )
    return {
        "reference_id": ref_id,
        "source_type": "catalog_regulation",
        "regulation_id": regulation_id,
        "title": reg.get("title"),
        "portal_label": portal_label,
        "legal_status": reg.get("legal_status"),
        "sync_status": sync_status,
    }
