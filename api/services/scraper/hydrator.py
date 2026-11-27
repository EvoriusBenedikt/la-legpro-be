"""Continuous auto-hydration worker for queued regulations (Phase 1).

Claims rows atomically from `scraper_crawl_queue` using `FOR UPDATE SKIP LOCKED`,
deduplicates PDFs by SHA-256 hash, routes low-text-density PDFs to OCR/VLM
fallback (auto-publishing straight to `indexed`), chunks/embeds into pgvector,
and retries transient failures with exponential backoff.
"""
from __future__ import annotations

import hashlib
import os
import uuid
from typing import Optional

from services import pg_service
from services.freshness.status_updater import ACTIVE_LEGAL_STATUSES
from services.scraper.bulk_ingestor import _resolve_and_download_pdf
from services.scraper.canonicalizer import merge_or_replace_regulation, normalize_legal_status
from services.scraper.category_classifier import classify_regulation_category
from services.scraper.pipeline import _ingest_pdf_for_regulation, _upsert_kg_node_and_edges

MAX_HYDRATION_ATTEMPTS = 4
_RETRY_BACKOFF_MINUTES = (5, 30, 120, 720)
_DIGITAL_TEXT_DENSITY_THRESHOLD = 120.0


def compute_file_sha256(file_path: str) -> str:
    """Return full lowercase hex SHA-256 digest of a file."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def measure_pdf_text_density(pdf_path: str) -> tuple[float, bool]:
    """Return (avg_chars_per_page, needs_ocr_vlm) for a PDF file."""
    try:
        import fitz

        doc = fitz.open(pdf_path)
        page_count = max(1, len(doc))
        total_chars = sum(len((doc.load_page(i).get_text("text") or "").strip()) for i in range(len(doc)))
        avg_chars = total_chars / page_count
        return avg_chars, avg_chars < _DIGITAL_TEXT_DENSITY_THRESHOLD
    except Exception:
        return 0.0, True


def claim_next_hydration_jobs(limit: int = 3) -> list[dict]:
    """Atomically claim up to `limit` queued jobs ordered by priority DESC, created_at ASC."""
    with pg_service.get_conn() as conn:
        with conn.transaction():
            rows = conn.execute(
                """
                SELECT *
                FROM scraper_crawl_queue
                WHERE hydration_status = 'queued'
                  AND (next_retry_at IS NULL OR next_retry_at <= NOW())
                ORDER BY priority DESC, created_at ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (limit,),
            ).fetchall()
            if not rows:
                return []
            ids = [r["id"] for r in rows]
            conn.execute(
                """
                UPDATE scraper_crawl_queue
                SET hydration_status = 'downloading',
                    status = 'processing',
                    updated_at = NOW()
                WHERE id = ANY(%s)
                """,
                (ids,),
            )
            return [dict(r) for r in rows]


def _schedule_retry_or_fail(qid: str, attempt_count: int, error_msg: str) -> str:
    """Apply exponential backoff or mark failed after MAX_HYDRATION_ATTEMPTS. Returns outcome."""
    next_attempt = attempt_count + 1
    truncated_err = (error_msg or "unknown_error")[:400]
    if next_attempt >= MAX_HYDRATION_ATTEMPTS:
        pg_service.execute(
            """
            UPDATE scraper_crawl_queue
            SET hydration_status = 'failed',
                status = 'failed',
                attempt_count = %s,
                retry_count = %s,
                last_error = %s,
                error_message = %s,
                updated_at = NOW()
            WHERE id = %s
            """,
            (next_attempt, next_attempt, truncated_err, truncated_err, qid),
        )
        return "failed"

    backoff_mins = _RETRY_BACKOFF_MINUTES[min(next_attempt - 1, len(_RETRY_BACKOFF_MINUTES) - 1)]
    pg_service.execute(
        """
        UPDATE scraper_crawl_queue
        SET hydration_status = 'queued',
            status = 'queued',
            attempt_count = %s,
            retry_count = %s,
            next_retry_at = NOW() + make_interval(mins => %s),
            last_error = %s,
            error_message = %s,
            updated_at = NOW()
        WHERE id = %s
        """,
        (next_attempt, next_attempt, backoff_mins, truncated_err, truncated_err, qid),
    )
    return "retried"


def _has_existing_hash_and_chunks(conn, sha256_prefix: str) -> Optional[int]:
    """Return existing regulation id if an identical PDF hash already has indexed chunks."""
    row = conn.execute(
        """
        SELECT r.id
        FROM regulations r
        WHERE r.content_hash = %s
          AND EXISTS (SELECT 1 FROM chunks c WHERE c.doc_id = r.id::text LIMIT 1)
        LIMIT 1
        """,
        (sha256_prefix,),
    ).fetchone()
    return row["id"] if row else None


def hydrate_single_job(row: dict) -> str:
    """Hydrate one claimed queue item into regulations + chunks. Returns status tag."""
    qid = row["id"]
    attempt_count = int(row.get("attempt_count") or 0)
    try:
        legal_status = normalize_legal_status(row.get("legal_status")) or "berlaku"
        if legal_status == "unknown":
            legal_status = "berlaku"
        cat_code = row.get("mapped_category_code") or classify_regulation_category(
            portal_key=row.get("portal_key") or "",
            jenis=row.get("jenis") or "",
            judul=row.get("tentang") or "",
            raw_subject=row.get("raw_subject") or "",
        )
        item = {
            "source_key": row["portal_key"],
            "jenis": row.get("jenis"),
            "nomor": row.get("nomor"),
            "tahun": row.get("tahun"),
            "judul": row.get("tentang"),
            "tentang": row.get("tentang"),
            "detail_url": row.get("source_url"),
            "download_url": row.get("pdf_url") or "",
            "legal_status": legal_status,
            "sektor": cat_code,
            "relations": [],
        }

        with pg_service.get_conn() as conn:
            with conn.transaction():
                outcome, reg_id, _ = merge_or_replace_regulation(conn, item, on_duplicate="skip")
                conn.execute(
                    "UPDATE regulations SET category_code = %s, legal_status = %s WHERE id = %s",
                    (cat_code, legal_status, reg_id),
                )
                _upsert_kg_node_and_edges(conn, reg_id, item)

        if legal_status == "dicabut" or outcome == "duplicate_skipped":
            pg_service.execute(
                """
                UPDATE scraper_crawl_queue
                SET hydration_status = 'indexed',
                    status = %s,
                    indexed_at = NOW(),
                    updated_at = NOW()
                WHERE id = %s
                """,
                ("skipped_repealed" if legal_status == "dicabut" else "dedup_merged", qid),
            )
            return "dedup_skipped"

        lpath = _resolve_and_download_pdf(
            row.get("source_url") or "",
            row.get("pdf_url") or "",
            f"{row['portal_key']}_{reg_id}",
        )
        if not lpath:
            return _schedule_retry_or_fail(qid, attempt_count, "pdf_download_unavailable")

        full_sha256 = compute_file_sha256(lpath)
        short_hash = full_sha256[:16]

        with pg_service.get_conn() as conn:
            dup_reg_id = _has_existing_hash_and_chunks(conn, short_hash)
        if dup_reg_id is not None and dup_reg_id != reg_id:
            pg_service.execute(
                "UPDATE regulations SET local_path = %s, content_hash = %s WHERE id = %s",
                (lpath, short_hash, reg_id),
            )
            pg_service.execute(
                """
                UPDATE scraper_crawl_queue
                SET hydration_status = 'indexed',
                    status = 'dedup_merged',
                    file_sha256 = %s,
                    indexed_at = NOW(),
                    updated_at = NOW()
                WHERE id = %s
                """,
                (full_sha256, qid),
            )
            return "dedup_skipped"

        pg_service.execute(
            "UPDATE scraper_crawl_queue SET hydration_status = 'extracting', file_sha256 = %s, updated_at = NOW() WHERE id = %s",
            (full_sha256, qid),
        )

        avg_chars, needs_ocr = measure_pdf_text_density(lpath)
        extraction_method = "ocr_vlm" if needs_ocr else "digital_text"
        extraction_confidence = 0.82 if needs_ocr else 0.98

        pg_service.execute(
            "UPDATE regulations SET local_path = %s, content_hash = %s WHERE id = %s",
            (lpath, short_hash, reg_id),
        )
        chunk_count = _ingest_pdf_for_regulation(reg_id, item, lpath)
        if chunk_count <= 0:
            return _schedule_retry_or_fail(qid, attempt_count, f"empty_extraction_chunks (avg_chars={avg_chars:.1f})")

        is_active = legal_status in ACTIVE_LEGAL_STATUSES
        pg_service.execute(
            "UPDATE chunks SET category_code = %s, is_active_law = %s WHERE doc_id = %s",
            (cat_code, is_active, str(reg_id)),
        )
        pg_service.execute(
            """
            UPDATE scraper_crawl_queue
            SET hydration_status = 'indexed',
                status = 'done',
                file_sha256 = %s,
                extraction_method = %s,
                extraction_confidence = %s,
                last_error = NULL,
                indexed_at = NOW(),
                updated_at = NOW()
            WHERE id = %s
            """,
            (full_sha256, extraction_method, extraction_confidence, qid),
        )
        return "indexed"
    except Exception as e:
        return _schedule_retry_or_fail(qid, attempt_count, str(e))


def run_hydration_batch(batch_size: int = 3) -> dict:
    """Claim and hydrate up to `batch_size` queued regulations."""
    jobs = claim_next_hydration_jobs(limit=batch_size)
    summary = {
        "claimed": len(jobs),
        "indexed": 0,
        "dedup_skipped": 0,
        "retried": 0,
        "failed": 0,
    }
    for job in jobs:
        outcome = hydrate_single_job(job)
        if outcome in summary:
            summary[outcome] += 1
    return summary
