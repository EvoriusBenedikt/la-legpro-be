"""Stage -> Inspect -> Commit URL preview pipeline & Reference Mode drawer service."""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import urllib.parse
import uuid
from typing import Optional

from services import pg_service
from services.db_service import log_audit
from services.embed_service import embed_documents
from services.safe_fetcher import SafeFetchError, safe_stream_fetch, sanitize_and_normalize_url
from services.scraper.url_importer import (
    DAILY_USER_URL_CAP,
    WORKSPACE_URL_CAP,
    DuplicateReferenceError,
    QuotaExceededError,
)
from services.url_extractor import UrlExtractionError, extract_url_payload

_BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
_PREVIEWS_DIR = os.path.join(_BASE_DIR, "data", "pdfs", "url_refs", "previews")
_COMMITTED_DIR = os.path.join(_BASE_DIR, "data", "pdfs", "url_refs", "committed")

_PREVIEW_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=2,
    thread_name_prefix="ref-url-preview",
)


class PreviewStateError(ValueError):
    """Raised on expired (410) or already-committed (409) preview commit attempts."""

    def __init__(self, message: str, status_code: int = 410):
        super().__init__(message)
        self.status_code = status_code


def _detect_language(text: str) -> str:
    sample = f" {text[:3000].lower()} "
    id_markers = (" yang ", " dan ", " dengan ", " untuk ", " pasal ", " ketentuan ", " kebijakan ")
    en_markers = (" the ", " and ", " with ", " for ", " section ", " policy ", " privacy ")
    id_score = sum(sample.count(m) for m in id_markers)
    en_score = sum(sample.count(m) for m in en_markers)
    return "ID" if id_score >= en_score else "EN"


def _extract_headings(text: str, limit: int = 30) -> list[str]:
    headings: list[str] = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or len(s) > 120:
            continue
        if s.startswith("#"):
            headings.append(s.lstrip("#").strip())
        elif re.match(r"^(Pasal\s+\d+|BAB\s+[IVXLC]+|\d+\.\s+[A-Z])", s, re.IGNORECASE):
            headings.append(s)
        if len(headings) >= limit:
            break
    return headings


def cleanup_expired_previews() -> int:
    """Delete expired preview rows and their temporary directories."""
    try:
        rows = pg_service.query(
            """
            DELETE FROM reference_previews
            WHERE status IN ('ready', 'discarded', 'failed')
              AND expires_at < NOW()
            RETURNING id
            """
        )
        for r in rows:
            pdir = os.path.join(_PREVIEWS_DIR, r["id"])
            if os.path.isdir(pdir):
                shutil.rmtree(pdir, ignore_errors=True)
        return len(rows)
    except Exception:
        return 0


def _run_preview_job(preview_id: str, report_id: str, user_id: str, fetch_url: str, sanitized_url: str) -> None:
    pdir = os.path.join(_PREVIEWS_DIR, preview_id)
    os.makedirs(pdir, exist_ok=True)
    tmp_path: Optional[str] = None
    try:
        fetched = safe_stream_fetch(fetch_url, dest_dir=pdir)
        tmp_path = fetched["local_path"]
        raw_path = os.path.join(pdir, "raw")
        if tmp_path != raw_path:
            os.replace(tmp_path, raw_path)
            tmp_path = raw_path

        text, title, fmt = extract_url_payload(raw_path, fetched["final_url"], fetched["content_type"])
        md_path = os.path.join(pdir, "extracted.md")
        with open(md_path, "w", encoding="utf-8") as mf:
            mf.write(text)

        words = len(re.findall(r"\S+", text))
        chars = len(text)
        page_count = None
        ocr_used = False
        warnings: list[str] = []

        if fmt == "pdf":
            try:
                import fitz

                doc = fitz.open(raw_path)
                page_count = len(doc)
                total_dig = sum(len((doc.load_page(i).get_text("text") or "").strip()) for i in range(page_count))
                if (total_dig / max(1, page_count)) < 120.0:
                    ocr_used = True
                    warnings.append("OCR was used on low-text pages â€” verify numbers and clauses before approving.")
            except Exception:
                pass

        estimated_chunks = max(1, round(chars / 1400))
        stats = {
            "word_count": words,
            "char_count": chars,
            "page_count": page_count,
            "estimated_chunks": estimated_chunks,
            "language": _detect_language(text),
            "ocr_used": ocr_used,
            "warnings": warnings,
            "headings": _extract_headings(text),
        }

        pg_service.execute(
            """
            UPDATE reference_previews
            SET status = 'ready',
                detected_title = %s,
                format = %s,
                file_sha256 = %s,
                source_url_sanitized = %s,
                stats_json = %s::jsonb,
                raw_path = %s,
                markdown_path = %s,
                error_message = NULL,
                updated_at = NOW()
            WHERE id = %s
            """,
            (
                title,
                fmt,
                fetched["file_sha256"],
                fetched["final_sanitized_url"],
                json.dumps(stats),
                raw_path,
                md_path,
                preview_id,
            ),
        )
    except (SafeFetchError, UrlExtractionError) as e:
        shutil.rmtree(pdir, ignore_errors=True)
        pg_service.execute(
            "UPDATE reference_previews SET status = 'failed', error_message = %s, updated_at = NOW() WHERE id = %s",
            (str(e)[:400], preview_id),
        )
        log_audit(str(user_id), "reference_url_preview_result", report_id, f"outcome={e.outcome} url={sanitized_url}")
    except Exception as e:
        shutil.rmtree(pdir, ignore_errors=True)
        pg_service.execute(
            "UPDATE reference_previews SET status = 'failed', error_message = %s, updated_at = NOW() WHERE id = %s",
            (str(e)[:400], preview_id),
        )
        log_audit(str(user_id), "reference_url_preview_result", report_id, f"outcome=failed_internal url={sanitized_url}")


def start_url_preview(report_id: str, user_id: str, raw_url: str) -> dict:
    """Validate URL, enforce daily quota & active URL dedup, and return 202 { preview_id }."""
    fetch_url, sanitized_url, url_hash = sanitize_and_normalize_url(raw_url)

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
    if int((day_row or {}).get("cnt") or 0) >= DAILY_USER_URL_CAP:
        log_audit(str(user_id), "reference_url_import_quota", report_id, f"outcome=quota_exceeded url={sanitized_url}")
        raise QuotaExceededError(f"Daily URL import limit ({DAILY_USER_URL_CAP}/day) reached. Try again tomorrow.")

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

    preview_id = uuid.uuid4().hex
    pg_service.execute(
        """
        INSERT INTO reference_previews
            (id, report_id, user_id, source_url_sanitized, fetch_url, normalized_url_hash, status)
        VALUES (%s, %s, %s, %s, %s, %s, 'fetching')
        """,
        (preview_id, report_id, str(user_id), sanitized_url, fetch_url, url_hash),
    )
    log_audit(str(user_id), "reference_url_import", report_id, f"status=preview_fetching url={sanitized_url}")
    _PREVIEW_EXECUTOR.submit(_run_preview_job, preview_id, report_id, str(user_id), fetch_url, sanitized_url)
    return {"preview_id": preview_id, "status": "fetching", "source_url_sanitized": sanitized_url}


def get_url_preview(preview_id: str, report_id: str, user_id: str) -> Optional[dict]:
    row = pg_service.query_one(
        "SELECT * FROM reference_previews WHERE id = %s AND report_id = %s AND user_id = %s",
        (preview_id, report_id, str(user_id)),
    )
    if not row:
        return None
    extracted_md = ""
    md_path = row.get("markdown_path")
    if row.get("status") == "ready" and md_path and os.path.exists(md_path):
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            extracted_md = f.read()
    return {
        "preview_id": row["id"],
        "status": row["status"],
        "detected_title": row.get("detected_title") or "",
        "format": row.get("format") or "html",
        "source_url_sanitized": row.get("source_url_sanitized") or "",
        "stats": row.get("stats_json") or {},
        "extracted_markdown": extracted_md,
        "error_message": row.get("error_message"),
        "expires_at": row["expires_at"].isoformat() if row.get("expires_at") else None,
    }


def discard_url_preview(preview_id: str, report_id: str, user_id: str) -> None:
    pg_service.execute(
        """
        UPDATE reference_previews
        SET status = 'discarded', updated_at = NOW()
        WHERE id = %s AND report_id = %s AND user_id = %s
          AND status IN ('fetching', 'ready', 'failed')
        """,
        (preview_id, report_id, str(user_id)),
    )
    pdir = os.path.join(_PREVIEWS_DIR, preview_id)
    if os.path.isdir(pdir):
        shutil.rmtree(pdir, ignore_errors=True)


def commit_url_preview(
    report_id: str,
    user_id: str,
    preview_id: str,
    display_title: Optional[str] = None,
    activate_immediately: bool = True,
) -> dict:
    """Atomically lock ready -> committing, move artifacts to permanent storage, and index chunks."""
    with pg_service.get_conn() as conn:
        with conn.transaction():
            claimed = conn.execute(
                """
                UPDATE reference_previews
                SET status = 'committing', updated_at = NOW()
                WHERE id = %s AND user_id = %s AND report_id = %s
                  AND status = 'ready' AND expires_at > NOW()
                RETURNING *
                """,
                (preview_id, str(user_id), report_id),
            ).fetchone()

            if not claimed:
                existing = conn.execute(
                    "SELECT status, expires_at FROM reference_previews WHERE id = %s AND user_id = %s AND report_id = %s",
                    (preview_id, str(user_id), report_id),
                ).fetchone()
                if existing and existing.get("status") in ("committing", "committed"):
                    raise PreviewStateError("This preview has already been committed.", status_code=409)
                raise PreviewStateError("Preview expired â€” click Re-fetch to load a fresh copy.", status_code=410)

    try:
        ws_row = pg_service.query_one(
            """
            SELECT COUNT(*) AS cnt
            FROM workspace_references
            WHERE report_id = %s AND source_type = 'url' AND status IN ('fetching', 'extracting', 'active')
            """,
            (report_id,),
        )
        if int((ws_row or {}).get("cnt") or 0) >= WORKSPACE_URL_CAP:
            raise QuotaExceededError(
                f"Workspace limit of {WORKSPACE_URL_CAP} URL references reached. Remove an old one first."
            )

        file_sha256 = claimed.get("file_sha256")
        if file_sha256:
            dup_sha = pg_service.query_one(
                "SELECT id FROM workspace_references WHERE report_id = %s AND file_sha256 = %s AND status = 'active' LIMIT 1",
                (report_id, file_sha256),
            )
            if dup_sha:
                raise DuplicateReferenceError("An identical document is already in this workspace.")

        md_src = claimed.get("markdown_path") or ""
        raw_src = claimed.get("raw_path") or ""
        if not md_src or not os.path.exists(md_src):
            raise PreviewStateError("Preview snapshot missing â€” click Re-fetch to load a fresh copy.", status_code=410)

        with open(md_src, "r", encoding="utf-8", errors="replace") as f:
            text = f.read()

        upload_id = str(uuid.uuid4())[:8]
        perm_dir = os.path.join(_COMMITTED_DIR, upload_id)
        os.makedirs(perm_dir, exist_ok=True)
        perm_md = os.path.join(perm_dir, "extracted.md")
        perm_raw = os.path.join(perm_dir, "raw")
        shutil.copy2(md_src, perm_md)
        if raw_src and os.path.exists(raw_src):
            shutil.copy2(raw_src, perm_raw)
        else:
            perm_raw = ""

        title = (display_title or "").strip()[:180] or (claimed.get("detected_title") or "Imported Reference")
        sanitized_url = claimed.get("source_url_sanitized") or ""
        host_label = urllib.parse.urlsplit(sanitized_url).hostname or "URL"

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
            raise PreviewStateError("Extracted content produced no indexable chunks.", status_code=400)

        embeddings = embed_documents([c["text"] for c in chunks])
        ref_id = uuid.uuid4().hex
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
                    INSERT INTO workspace_references
                        (id, report_id, user_id, source_type, upload_id, title, source_url,
                         source_url_sanitized, normalized_url_hash, file_sha256, local_path,
                         markdown_path, format, stats_json, portal_label, legal_status_snapshot,
                         status, fetched_at, last_verified_at)
                    VALUES (%s, %s, %s, 'url', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'Internal Â· URL', 'active', NOW(), NOW())
                    """,
                    (
                        ref_id,
                        report_id,
                        str(user_id),
                        upload_id,
                        title,
                        sanitized_url,
                        sanitized_url,
                        claimed.get("normalized_url_hash"),
                        file_sha256,
                        perm_raw or None,
                        perm_md,
                        claimed.get("format") or "html",
                        json.dumps(claimed.get("stats_json") or {}),
                        host_label,
                    ),
                )
                if not activate_immediately:
                    conn.execute(
                        "INSERT INTO rag_source_exclusions (user_id, source_ref) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (str(user_id), f"internal:{upload_id}"),
                    )
                conn.execute(
                    "UPDATE reference_previews SET status = 'committed', updated_at = NOW() WHERE id = %s",
                    (preview_id,),
                )

        shutil.rmtree(os.path.join(_PREVIEWS_DIR, preview_id), ignore_errors=True)
        log_audit(str(user_id), "reference_url_commit", report_id, f"upload_id={upload_id} chunks={len(chunks)} url={sanitized_url}")
        return {
            "reference_id": ref_id,
            "upload_id": upload_id,
            "source_ref": f"internal:{upload_id}",
            "title": title,
            "chunks": len(chunks),
            "active": activate_immediately,
        }
    except (QuotaExceededError, DuplicateReferenceError, PreviewStateError):
        pg_service.execute(
            "UPDATE reference_previews SET status = 'ready', updated_at = NOW() WHERE id = %s AND status = 'committing'",
            (preview_id,),
        )
        raise
    except Exception:
        pg_service.execute(
            "UPDATE reference_previews SET status = 'ready', updated_at = NOW() WHERE id = %s AND status = 'committing'",
            (preview_id,),
        )
        raise


def get_workspace_reference_preview(report_id: str, upload_id: str, user_id: str) -> Optional[dict]:
    """Return full metadata, extracted content, and indexed RAG slices for the Reference Mode drawer."""
    clean_uid = upload_id.lower()
    like_pattern = f"internal_{clean_uid}_%"
    source_ref = f"internal:{clean_uid}"

    chunk_rows = pg_service.query(
        """
        SELECT id, text, window_context, judul, filename
        FROM chunks
        WHERE visibility = 'private' AND user_id = %s AND doc_id IS NULL AND id LIKE %s
        ORDER BY id ASC
        """,
        (str(user_id), like_pattern),
    )
    meta = None
    try:
        meta = pg_service.query_one(
            """
            SELECT *
            FROM workspace_references
            WHERE upload_id = %s AND user_id = %s AND (report_id = %s OR report_id IS NULL)
            LIMIT 1
            """,
            (clean_uid, str(user_id), report_id),
        )
    except Exception:
        meta = None

    if not chunk_rows and not meta:
        return None

    excluded = bool(
        pg_service.query_one(
            "SELECT 1 FROM rag_source_exclusions WHERE user_id = %s AND source_ref = %s",
            (str(user_id), source_ref),
        )
    )

    content_markdown = ""
    md_path = (meta or {}).get("markdown_path")
    if md_path and os.path.exists(md_path):
        with open(md_path, "r", encoding="utf-8", errors="replace") as f:
            content_markdown = f.read()
    elif chunk_rows:
        content_markdown = "\n\n".join(c["text"] for c in chunk_rows)

    chunks_payload = []
    for idx, c in enumerate(chunk_rows, start=1):
        txt = c.get("text") or ""
        first_line = next((ln.strip().lstrip("#").strip() for ln in txt.splitlines() if ln.strip()), f"Slice {idx}")
        chunks_payload.append({
            "id": c["id"],
            "index": idx,
            "heading": first_line[:90],
            "token_estimate": max(1, round(len(txt.split()) * 1.3)),
            "text": txt,
        })

    display_title = (meta or {}).get("title") or (chunk_rows[0].get("judul") if chunk_rows else "Reference Document")
    raw_file_path, detected_ext = find_workspace_reference_file(report_id, clean_uid, user_id)
    fmt = (meta or {}).get("format") or (detected_ext.lstrip(".") if detected_ext else "pdf")
    return {
        "upload_id": clean_uid,
        "source_ref": source_ref,
        "display_title": display_title,
        "source_type": (meta or {}).get("source_type") or "internal_upload",
        "source_url_sanitized": (meta or {}).get("source_url_sanitized") or (meta or {}).get("source_url") or "",
        "format": fmt,
        "has_raw_file": bool(raw_file_path),
        "stats": (meta or {}).get("stats_json") or {},
        "fetched_at": meta["fetched_at"].isoformat() if meta and meta.get("fetched_at") else None,
        "is_active": not excluded,
        "content_markdown": content_markdown,
        "chunks": chunks_payload,
    }


def _sniff_file_ext(path: str) -> str:
    try:
        with open(path, "rb") as f:
            head = f.read(8)
        if head.startswith(b"%PDF-"):
            return ".pdf"
        if head.startswith(b"PK\x03\x04"):
            return ".docx"
    except Exception:
        pass
    return ""


def find_workspace_reference_file(report_id: str, upload_id: str, user_id: str) -> tuple[Optional[str], str]:
    """Locate the raw file on disk for an uploaded or URL-imported internal reference."""
    import glob

    clean_uid = upload_id.lower()
    meta = None
    try:
        meta = pg_service.query_one(
            """
            SELECT local_path, format, title
            FROM workspace_references
            WHERE upload_id = %s AND user_id = %s AND (report_id = %s OR report_id IS NULL)
            LIMIT 1
            """,
            (clean_uid, str(user_id), report_id),
        )
    except Exception:
        meta = None

    if meta and meta.get("local_path") and os.path.isfile(meta["local_path"]):
        fmt = (meta.get("format") or "").lower()
        ext = f".{fmt}" if fmt else os.path.splitext(meta["local_path"])[1].lower()
        if ext not in (".pdf", ".docx", ".pptx"):
            ext = _sniff_file_ext(meta["local_path"]) or ext
        return meta["local_path"], ext

    # Uploaded internal docs live in data/pdfs/internal_<upload_id>_<filename>
    pdfs_dir = os.path.join(_BASE_DIR, "data", "pdfs")
    matches = glob.glob(os.path.join(pdfs_dir, f"internal_{clean_uid}_*"))
    for m in matches:
        if os.path.isfile(m):
            ext = os.path.splitext(m)[1].lower()
            if ext not in (".pdf", ".docx", ".pptx"):
                ext = _sniff_file_ext(m) or ext
            return m, ext

    # Committed URL imports also store raw at data/pdfs/url_refs/committed/<upload_id>/raw
    committed_raw = os.path.join(_COMMITTED_DIR, clean_uid, "raw")
    if os.path.isfile(committed_raw):
        fmt = ((meta or {}).get("format") or "").lower()
        ext = f".{fmt}" if fmt else _sniff_file_ext(committed_raw)
        return committed_raw, ext

    return None, ""
