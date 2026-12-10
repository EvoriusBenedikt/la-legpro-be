"""SOP Studio API router for Category 2 (Cases 8-12)."""
from __future__ import annotations

import io
import json
import os
import re
import uuid
import zipfile
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import auth
from services import pg_service, qa_audit_service, rate_limit, sop_service
from services.llm_client import track_llm_usage
from services.sop_template_engine import (
    export_compliance_matrix_docx,
    export_revision_comparison_docx,
    export_sop_docx,
    extract_docx_sections,
    inspect_docx_template,
)

router = APIRouter(prefix="/api/sop", tags=["sop-studio"])

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SOP_TEMPLATES_DIR = os.path.join(BASE_DIR, "data", "sop_templates")
MAX_DOCX_BYTES = 20 * 1024 * 1024  # 20 MB


def _require_sop_user(current_user: dict = Depends(auth.require_role("pengguna"))) -> dict:
    """Enforce FR-24: system admin cannot access business/SOP document content."""
    if (current_user.get("role") or "pengguna").lower() == "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin sistem tidak memiliki kewenangan untuk mengakses konten SOP.",
        )
    return current_user


def _is_valid_docx_bytes(raw_bytes: bytes) -> bool:
    if not raw_bytes or not raw_bytes.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
            return "word/document.xml" in zf.namelist()
    except Exception:
        return False


def _extract_pdf_text_sync(raw_bytes: bytes) -> tuple[str, int, str]:
    """Extract page-delimited text from PDF bytes using PyMuPDF (fitz)."""
    import fitz

    try:
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"File PDF tidak valid atau rusak: {exc}")

    try:
        page_count = len(doc)
        pages: list[str] = []
        for idx in range(page_count):
            raw_page = doc.load_page(idx).get_text("text") or ""
            cleaned = raw_page.replace("\x00", "")
            cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
            cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
            if cleaned:
                pages.append(f"--- Halaman {idx + 1} ---\n{cleaned}")
        full_text = "\n\n".join(pages).strip()
    finally:
        doc.close()

    if len(full_text) < 30:
        raise HTTPException(
            status_code=422,
            detail=(
                "PDF tampak berupa hasil pindai (scan) tanpa teks tertanam. "
                "Silakan gunakan PDF berbasis teks, unggah DOCX/TXT, atau tempel teks secara manual."
            ),
        )
    return full_text, page_count, "pymupdf"


def _save_sop_run(
    *,
    user_id: str,
    mode: str,
    title: str,
    input_meta: dict[str, Any],
    result: dict[str, Any],
) -> str:
    run_id = str(uuid.uuid4())
    draft_html = result.get("draft_html")
    approval_status = result.get("approval_status") or sop_service.APPROVAL_STATUS_DRAFT
    auto_approved = bool(result.get("auto_approved", False))
    try:
        pg_service.execute(
            "INSERT INTO sop_runs "
            "(id, user_id, mode, title, input_meta_json, result_json, draft_html, approval_status, auto_approved) "
            "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s)",
            (
                run_id,
                user_id,
                mode,
                title,
                json.dumps(input_meta, ensure_ascii=False, default=str),
                json.dumps(result, ensure_ascii=False, default=str),
                draft_html,
                approval_status,
                auto_approved,
            ),
        )
    except Exception:
        # Keep response resilient if run persistence fails in partial test envs
        pass
    return run_id


def _audit_sop_call(
    *,
    user: dict,
    flow_type: str,
    question_text: str,
    answer_text: str,
    sources: Any = None,
    usage: Optional[dict] = None,
) -> None:
    try:
        qa_audit_service.record_qa_audit(
            user=user,
            flow_type=flow_type,
            question_text=question_text[:4000],
            answer_text=answer_text[:8000],
            sources=sources,
            model_name=(usage or {}).get("model_name"),
            tokens_used=(usage or {}).get("tokens_used"),
            latency_ms=(usage or {}).get("latency_ms"),
        )
    except Exception:
        pass


# ── Request Schemas ───────────────────────────────────────────────────────────

class TextSourceItem(BaseModel):
    name: str = "Dokumen"
    text: str
    role: Literal["primary", "supporting"] = "primary"


class SopDraftRequest(BaseModel):
    prompt: str = Field(..., min_length=3)
    reg_ids: list[str] = Field(default_factory=list)
    regulation_texts: list[TextSourceItem] = Field(default_factory=list)
    example_sop_text: Optional[str] = None
    template_id: Optional[str] = None
    document_level: Literal["KEBIJAKAN", "BPP", "SOP", "JUKNIS"] = "SOP"


class SopReviseRequest(BaseModel):
    existing_sop_text: str = Field(..., min_length=10)
    old_regulation_text: str = Field(..., min_length=10)
    new_regulation_text: str = Field(..., min_length=10)
    prompt: str = ""


class SopComplianceMatrixRequest(BaseModel):
    regulation_text: str = ""
    reg_ids: list[str] = Field(default_factory=list)
    internal_sops: list[TextSourceItem] = Field(default_factory=list)
    prompt: str = ""


class SopTemplateDraftRequest(BaseModel):
    template_id: str
    approved_example_text: Optional[str] = None
    regulation_texts: list[TextSourceItem] = Field(default_factory=list)
    reg_ids: list[str] = Field(default_factory=list)
    prompt: str = Field(..., min_length=3)
    title: Optional[str] = None


class SopValidateRequest(BaseModel):
    draft_text: str = Field(..., min_length=10)
    source_regulations: list[TextSourceItem] = Field(default_factory=list)
    reference_sops: list[TextSourceItem] = Field(default_factory=list)
    prompt: str = ""


# ── Template Endpoints ────────────────────────────────────────────────────────

@router.post("/templates/upload")
async def upload_sop_template(
    file: UploadFile = File(...),
    title: str = Form(...),
    description: str = Form(""),
    current_user: dict = Depends(_require_sop_user),
):
    filename = os.path.basename(file.filename or "")
    if not filename.lower().endswith(".docx"):
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Hanya file template .docx yang didukung.",
        )

    raw_bytes = await file.read()
    if len(raw_bytes) > MAX_DOCX_BYTES:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, detail="Ukuran file maksimal 20MB.")
    if not _is_valid_docx_bytes(raw_bytes):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File bukan dokumen .docx yang valid.",
        )

    tpl_id = str(uuid.uuid4())
    tpl_dir = os.path.join(SOP_TEMPLATES_DIR, tpl_id)
    os.makedirs(tpl_dir, exist_ok=True)
    safe_name = re.sub(r"[^A-Za-z0-9._-]", "_", filename)
    file_path = os.path.join(tpl_dir, safe_name)

    with open(file_path, "wb") as f:
        f.write(raw_bytes)

    structure = await run_in_threadpool(inspect_docx_template, file_path)
    pg_service.execute(
        "INSERT INTO sop_templates "
        "(id, user_id, title, description, source_filename, file_path, structure_json, style_reference_text) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)",
        (
            tpl_id,
            str(current_user["id"]),
            title.strip(),
            description.strip(),
            filename,
            file_path,
            json.dumps(structure, ensure_ascii=False),
            structure.get("outline_text", ""),
        ),
    )

    return {
        "id": tpl_id,
        "title": title.strip(),
        "description": description.strip(),
        "source_filename": filename,
        "structure": structure,
    }


@router.get("/templates")
def list_sop_templates(current_user: dict = Depends(_require_sop_user)):
    rows = pg_service.query(
        "SELECT id, user_id, title, description, source_filename, structure_json, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        "FROM sop_templates WHERE user_id = %s OR user_id = 'global' "
        "ORDER BY created_at DESC",
        (str(current_user["id"]),),
    )
    return {"templates": rows or []}


@router.delete("/templates/{template_id}")
def delete_sop_template(template_id: str, current_user: dict = Depends(_require_sop_user)):
    row = pg_service.query_one(
        "SELECT id, user_id, file_path FROM sop_templates WHERE id = %s",
        (template_id,),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Template tidak ditemukan.")
    if str(row.get("user_id")) != str(current_user["id"]):
        raise HTTPException(status_code=403, detail="Tidak memiliki izin menghapus template ini.")

    pg_service.execute("DELETE FROM sop_templates WHERE id = %s AND user_id = %s", (template_id, str(current_user["id"])))
    fpath = row.get("file_path")
    if fpath and os.path.exists(fpath):
        try:
            os.remove(fpath)
        except OSError:
            pass
    return {"deleted": True, "id": template_id}


@router.post("/extract-text")
async def extract_sop_text(
    file: UploadFile = File(...),
    current_user: dict = Depends(_require_sop_user),
):
    """Extract plain text from uploaded .pdf/.docx/.txt/.md for SOP Studio inputs."""
    filename = os.path.basename(file.filename or "")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in {".pdf", ".docx", ".txt", ".md"}:
        raise HTTPException(status_code=415, detail="Gunakan file .pdf, .docx, .txt, atau .md.")
    raw = await file.read()
    if len(raw) > MAX_DOCX_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 20MB.")

    page_count: Optional[int] = None
    extraction_method = "plain_text"

    if ext == ".pdf":
        if not raw.startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="File bukan dokumen .pdf yang valid.")
        text, page_count, extraction_method = await run_in_threadpool(_extract_pdf_text_sync, raw)
    elif ext == ".docx":
        if not _is_valid_docx_bytes(raw):
            raise HTTPException(status_code=400, detail="File .docx tidak valid.")
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        try:
            sections = await run_in_threadpool(extract_docx_sections, tmp_path, True)
            text = "\n\n".join(s["raw"] for s in sections)
            extraction_method = "python_docx"
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    else:
        text = raw.decode("utf-8", errors="replace").replace("\x00", "")

    return {
        "filename": filename,
        "text": text,
        "char_count": len(text),
        "page_count": page_count,
        "extraction_method": extraction_method,
    }


@router.get("/regulations")
def list_sop_regulations(
    q: str = "",
    limit: int = 50,
    current_user: dict = Depends(_require_sop_user),
):
    """Search non-private indexed regulations for SOP Studio multi-select picker."""
    safe_limit = max(1, min(limit, 100))
    search_q = (q or "").strip()
    where_clauses = [
        "COALESCE(r.jenis, '') <> 'Dokumen Internal'",
        "COALESCE(r.klasifikasi, 'Publik') NOT IN ('Rahasia', 'Terbatas')",
    ]
    params: list[Any] = []
    if search_q:
        like = f"%{search_q}%"
        where_clauses.append("(COALESCE(r.judul, '') ILIKE %s OR COALESCE(r.nomor, '') ILIKE %s OR COALESCE(r.jenis, '') ILIKE %s)")
        params.extend([like, like, like])

    params.append(safe_limit)
    rows = pg_service.query(
        f"""
        SELECT
            r.id::text AS id,
            COALESCE(NULLIF(r.judul, ''), NULLIF(r.nomor, ''), 'Regulasi #' || r.id::text) AS title,
            r.nomor AS regulation_number,
            COUNT(c.id)::int AS chunk_count
        FROM regulations r
        LEFT JOIN chunks c ON c.doc_id::text = r.id::text
        WHERE {' AND '.join(where_clauses)}
        GROUP BY r.id, r.judul, r.nomor
        ORDER BY chunk_count DESC, r.id DESC
        LIMIT %s
        """,
        tuple(params),
    )

    items = []
    for r in rows or []:
        reg_num = r.get("regulation_number") or ""
        title_str = r.get("title") or ""
        ym = re.search(r"\b((?:19|20)\d{2})\b", f"{reg_num} {title_str}")
        items.append({
            "id": str(r["id"]),
            "title": title_str,
            "regulation_number": reg_num or None,
            "year": int(ym.group(1)) if ym else None,
            "chunk_count": int(r.get("chunk_count") or 0),
        })
    return {"items": items}


# ── Cases 8-12 Pipeline Endpoints ─────────────────────────────────────────────

@router.post("/draft")
async def create_sop_draft(
    req: SopDraftRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    template_structure = None
    template_path = None
    if req.template_id:
        tpl = pg_service.query_one(
            "SELECT structure_json, file_path FROM sop_templates WHERE id = %s AND (user_id = %s OR user_id = 'global')",
            (req.template_id, str(current_user["id"])),
        )
        if tpl:
            template_structure = tpl.get("structure_json")
            template_path = tpl.get("file_path")

    def _run():
        with track_llm_usage() as usage:
            res = sop_service.generate_sop_draft(
                prompt=req.prompt,
                reg_ids=req.reg_ids,
                regulation_texts=[r.model_dump() for r in req.regulation_texts],
                example_sop_text=req.example_sop_text,
                template_structure=template_structure,
                current_user=current_user,
                document_level=req.document_level,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="draft",
        title=result.get("title") or "Draft SOP",
        input_meta={
            "prompt": req.prompt,
            "reg_ids": req.reg_ids,
            "template_id": req.template_id,
            "template_path": template_path,
        },
        result=result,
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_draft",
        question_text=req.prompt,
        answer_text=result.get("draft_markdown", ""),
        sources=result.get("sources_used"),
        usage=usage,
    )
    return {"run_id": run_id, **result}


@router.post("/revise")
async def revise_sop(
    req: SopReviseRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    def _run():
        with track_llm_usage() as usage:
            res = sop_service.revise_sop_for_regulation_change(
                existing_sop_text=req.existing_sop_text,
                old_regulation_text=req.old_regulation_text,
                new_regulation_text=req.new_regulation_text,
                prompt=req.prompt,
                current_user=current_user,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="revise",
        title=result.get("title") or "Usulan Revisi SOP",
        input_meta={"prompt": req.prompt},
        result=result,
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_revise",
        question_text=req.prompt or "Revisi SOP akibat perubahan regulasi",
        answer_text=result.get("revised_full_markdown", ""),
        usage=usage,
    )
    return {"run_id": run_id, **result}


@router.post("/compliance-matrix")
async def create_compliance_matrix(
    req: SopComplianceMatrixRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    if not req.regulation_text.strip() and not req.reg_ids:
        raise HTTPException(status_code=400, detail="Harap sediakan teks regulasi atau pilih reg_id.")
    if not req.internal_sops:
        raise HTTPException(status_code=400, detail="Harap sediakan minimal 1 SOP internal untuk dipetakan.")

    def _run():
        with track_llm_usage() as usage:
            res = sop_service.build_compliance_mapping(
                regulation_text=req.regulation_text,
                reg_ids=req.reg_ids,
                internal_sops=[s.model_dump() for s in req.internal_sops],
                prompt=req.prompt,
                current_user=current_user,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="compliance_matrix",
        title=result.get("title") or "Matriks Pemetaan Kepatuhan",
        input_meta={"reg_ids": req.reg_ids, "sop_count": len(req.internal_sops)},
        result=result,
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_compliance_matrix",
        question_text=req.prompt or "Pemetaan kepatuhan regulasi vs SOP",
        answer_text=result.get("matrix_markdown", ""),
        usage=usage,
    )
    return {"run_id": run_id, **result}


@router.post("/template-draft")
async def create_sop_from_template(
    req: SopTemplateDraftRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    tpl = pg_service.query_one(
        "SELECT id, title, file_path, structure_json FROM sop_templates "
        "WHERE id = %s AND (user_id = %s OR user_id = 'global')",
        (req.template_id, str(current_user["id"])),
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template Bank tidak ditemukan.")

    tpl_structure = tpl.get("structure_json") or {}

    def _run():
        with track_llm_usage() as usage:
            res = sop_service.generate_sop_from_bank_template(
                template_structure=tpl_structure,
                approved_example_text=req.approved_example_text,
                regulation_texts=[r.model_dump() for r in req.regulation_texts],
                reg_ids=req.reg_ids,
                prompt=req.prompt,
                title=req.title,
                current_user=current_user,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="template_draft",
        title=result.get("title") or tpl.get("title") or "Draft SOP Template Bank",
        input_meta={"template_id": req.template_id, "template_path": tpl.get("file_path")},
        result=result,
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_template_draft",
        question_text=req.prompt,
        answer_text=result.get("draft_markdown", ""),
        usage=usage,
    )
    return {"run_id": run_id, **result}


@router.post("/validate")
async def validate_sop(
    req: SopValidateRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    def _run():
        with track_llm_usage() as usage:
            res = sop_service.validate_sop_draft(
                draft_text=req.draft_text,
                source_regulations=[r.model_dump() for r in req.source_regulations],
                reference_sops=[s.model_dump() for s in req.reference_sops],
                prompt=req.prompt,
                current_user=current_user,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="validate",
        title=result.get("title") or "Hasil Validasi Draft SOP",
        input_meta={"prompt": req.prompt},
        result=result,
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_validate",
        question_text=req.prompt or "Validasi draft SOP",
        answer_text=json.dumps(result.get("summary") or {}, ensure_ascii=False),
        usage=usage,
    )
    return {"run_id": run_id, **result}


# ── Runs History & DOCX Export ────────────────────────────────────────────────

@router.get("/runs")
def list_sop_runs(
    mode: Optional[str] = None,
    q: Optional[str] = None,
    current_user: dict = Depends(_require_sop_user),
):
    where_clauses = ["user_id = %s"]
    params: list[Any] = [str(current_user["id"])]
    if mode and mode.strip():
        where_clauses.append("mode = %s")
        params.append(mode.strip())
    if q and q.strip():
        where_clauses.append("COALESCE(title, '') ILIKE %s")
        params.append(f"%{q.strip()}%")

    rows = pg_service.query(
        f"SELECT id, mode, title, approval_status, auto_approved, input_meta_json, "
        f"to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        f"FROM sop_runs WHERE {' AND '.join(where_clauses)} ORDER BY created_at DESC LIMIT 50",
        tuple(params),
    )
    return {"runs": rows or []}


@router.get("/runs/{run_id}")
def get_sop_run(run_id: str, current_user: dict = Depends(_require_sop_user)):
    row = pg_service.query_one(
        "SELECT id, mode, title, input_meta_json, result_json, draft_html, approval_status, auto_approved, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        "FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")
    return row


@router.post("/runs/{run_id}/export/docx")
async def export_sop_run_docx(
    run_id: str,
    export_format: Literal["default", "comparison_matrix"] = "default",
    current_user: dict = Depends(_require_sop_user),
):
    row = pg_service.query_one(
        "SELECT id, mode, title, input_meta_json, result_json FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")

    mode = row.get("mode")
    result = row.get("result_json") or {}
    input_meta = row.get("input_meta_json") or {}
    title = str(result.get("title") or row.get("title") or "Draft_SOP")

    if export_format == "comparison_matrix":
        docx_bytes = await run_in_threadpool(export_revision_comparison_docx, result)
    elif mode == "compliance_matrix":
        docx_bytes = await run_in_threadpool(export_compliance_matrix_docx, result)
    else:
        content = result.get("draft_markdown") or result.get("revised_full_markdown") or ""
        if not content:
            raise HTTPException(status_code=400, detail="Hasil tidak memiliki konten SOP untuk diekspor.")
        template_path = input_meta.get("template_path")
        metadata = result.get("metadata_values") or {}
        if result.get("document_number_placeholder"):
            metadata.setdefault("document_number", result["document_number_placeholder"])
        docx_bytes = await run_in_threadpool(
            export_sop_docx,
            content,
            template_path=template_path,
            title=title,
            metadata=metadata,
            is_html=False,
        )

    safe_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", title).strip("_") or "Draft_SOP"
    return Response(
        content=docx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f'attachment; filename="{safe_filename}_DRAFT.docx"'},
    )


# ── Phase 2: Section Editing, Targeted Regen & Validation Fix Patching ───────

class SectionPatchRequest(BaseModel):
    section_key: str = Field(..., min_length=1)
    content_markdown: str


class SectionRegenerateRequest(BaseModel):
    section_key: str = Field(..., min_length=1)
    instruction: str = Field(..., min_length=3)
    preserve_citations: bool = True


class ApplyValidationFixesRequest(BaseModel):
    validation_run_id: str
    selected_finding_indices: list[int] = Field(default_factory=list)
    internal_decisions: dict[str, str] = Field(default_factory=dict)


_V2_SCHEMA_READY = False


def _ensure_sop_v2_schema() -> None:
    """Idempotently ensure Phase 2/3 columns & tables exist even if 057 migration hasn't been run manually."""
    global _V2_SCHEMA_READY
    if _V2_SCHEMA_READY:
        return
    try:
        pg_service.execute(
            "ALTER TABLE sop_runs "
            "ADD COLUMN IF NOT EXISTS parent_run_id TEXT, "
            "ADD COLUMN IF NOT EXISTS version_number INTEGER NOT NULL DEFAULT 1, "
            "ADD COLUMN IF NOT EXISTS document_level VARCHAR(32) NOT NULL DEFAULT 'SOP', "
            "ADD COLUMN IF NOT EXISTS review_stage VARCHAR(32) NOT NULL DEFAULT 'DRAFT_AWAL', "
            "ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()"
        )
        pg_service.execute(
            "CREATE TABLE IF NOT EXISTS sop_run_comments ("
            "id TEXT PRIMARY KEY, "
            "run_id TEXT NOT NULL, "
            "section_key VARCHAR(128) NOT NULL, "
            "user_id TEXT NOT NULL, "
            "comment_text TEXT NOT NULL, "
            "resolved BOOLEAN NOT NULL DEFAULT FALSE, "
            "created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
        )
        _V2_SCHEMA_READY = True
    except Exception:
        pass


@router.patch("/runs/{run_id}/sections")
def patch_sop_run_section(
    run_id: str,
    req: SectionPatchRequest,
    current_user: dict = Depends(_require_sop_user),
):
    """Deterministically edit a single section of a user's SOP run (no LLM call)."""
    _ensure_sop_v2_schema()
    row = pg_service.query_one(
        "SELECT id, mode, title, result_json FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")

    try:
        updated = sop_service.update_sop_run_section(
            row.get("result_json") or {},
            req.section_key,
            req.content_markdown,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    pg_service.execute(
        "UPDATE sop_runs SET result_json = %s::jsonb, draft_html = %s, "
        "approval_status = %s, auto_approved = FALSE, updated_at = NOW() "
        "WHERE id = %s AND user_id = %s",
        (
            json.dumps(updated, ensure_ascii=False, default=str),
            updated.get("draft_html"),
            sop_service.APPROVAL_STATUS_DRAFT,
            run_id,
            str(current_user["id"]),
        ),
    )
    return {"run_id": run_id, **updated}


@router.post("/runs/{run_id}/regenerate-section")
async def regenerate_sop_run_section(
    run_id: str,
    req: SectionRegenerateRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    """Targeted low-temp LLM regeneration of a single section, preserving sibling sections verbatim."""
    _ensure_sop_v2_schema()
    row = pg_service.query_one(
        "SELECT id, mode, title, result_json FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")

    def _run():
        with track_llm_usage() as usage:
            updated, diff_unified = sop_service.regenerate_sop_run_section(
                row.get("result_json") or {},
                req.section_key,
                req.instruction,
                preserve_citations=req.preserve_citations,
            )
            return updated, diff_unified, usage

    try:
        updated, diff_unified, usage = await run_in_threadpool(_run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    pg_service.execute(
        "UPDATE sop_runs SET result_json = %s::jsonb, draft_html = %s, "
        "approval_status = %s, auto_approved = FALSE, updated_at = NOW() "
        "WHERE id = %s AND user_id = %s",
        (
            json.dumps(updated, ensure_ascii=False, default=str),
            updated.get("draft_html"),
            sop_service.APPROVAL_STATUS_DRAFT,
            run_id,
            str(current_user["id"]),
        ),
    )
    _audit_sop_call(
        user=current_user,
        flow_type="sop_regenerate_section",
        question_text=f"[{req.section_key}] {req.instruction}",
        answer_text=diff_unified or "(no diff)",
        usage=usage,
    )
    return {"run_id": run_id, "section_diff": diff_unified, **updated}


@router.post("/runs/{run_id}/apply-validation-fixes")
async def apply_validation_fixes(
    run_id: str,
    req: ApplyValidationFixesRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    """Apply selected validation findings + internal decisions to create a linked v2 child run."""
    _ensure_sop_v2_schema()
    parent = pg_service.query_one(
        "SELECT id, mode, title, result_json, COALESCE(version_number, 1) AS version_number "
        "FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not parent:
        raise HTTPException(status_code=404, detail="Riwayat SOP induk tidak ditemukan.")

    val_run = pg_service.query_one(
        "SELECT id, result_json FROM sop_runs WHERE id = %s AND user_id = %s",
        (req.validation_run_id, str(current_user["id"])),
    )
    if not val_run:
        raise HTTPException(status_code=404, detail="Hasil validasi tidak ditemukan.")

    parent_res = parent.get("result_json") or {}
    draft_text = parent_res.get("draft_markdown") or parent_res.get("revised_full_markdown") or ""
    if not draft_text:
        raise HTTPException(status_code=400, detail="Run induk tidak memiliki konten draft untuk diperbaiki.")

    findings = (val_run.get("result_json") or {}).get("findings") or []

    def _run():
        with track_llm_usage() as usage:
            patched = sop_service.apply_validation_fixes_to_draft(
                draft_text=draft_text,
                findings=findings,
                selected_indices=req.selected_finding_indices,
                internal_decisions=req.internal_decisions,
                title=f"{parent.get('title') or 'Draft SOP'} (v{int(parent.get('version_number') or 1) + 1})",
            )
            return patched, usage

    try:
        patched, usage = await run_in_threadpool(_run)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    next_version = int(parent.get("version_number") or 1) + 1
    child_run_id = str(uuid.uuid4())
    try:
        pg_service.execute(
            "INSERT INTO sop_runs "
            "(id, user_id, mode, title, input_meta_json, result_json, draft_html, "
            "approval_status, auto_approved, parent_run_id, version_number) "
            "VALUES (%s, %s, 'draft', %s, %s::jsonb, %s::jsonb, %s, %s, FALSE, %s, %s)",
            (
                child_run_id,
                str(current_user["id"]),
                patched["title"],
                json.dumps(
                    {
                        "parent_run_id": run_id,
                        "validation_run_id": req.validation_run_id,
                        "selected_finding_indices": req.selected_finding_indices,
                    },
                    ensure_ascii=False,
                ),
                json.dumps(patched, ensure_ascii=False, default=str),
                patched.get("draft_html"),
                sop_service.APPROVAL_STATUS_DRAFT,
                run_id,
                next_version,
            ),
        )
    except Exception:
        pass

    _audit_sop_call(
        user=current_user,
        flow_type="sop_apply_validation_fixes",
        question_text=f"Apply {len(req.selected_finding_indices)} validation fixes to {run_id}",
        answer_text=patched.get("draft_markdown", ""),
        usage=usage,
    )
    return {
        "run_id": child_run_id,
        "parent_run_id": run_id,
        "version_number": next_version,
        **patched,
    }


# ── Phase 3: Pre-Approval Review Stage & Section Comments ────────────────────

class ReviewStagePatchRequest(BaseModel):
    review_stage: Literal["DRAFT_AWAL", "REVIEW_UNIT", "SIAP_DIAJUKAN"]


class SectionCommentCreateRequest(BaseModel):
    section_key: str = Field(..., min_length=1, max_length=128)
    comment_text: str = Field(..., min_length=1, max_length=2000)


class SectionCommentResolveRequest(BaseModel):
    resolved: bool


@router.patch("/runs/{run_id}/review-stage")
def update_sop_review_stage(
    run_id: str,
    req: ReviewStagePatchRequest,
    current_user: dict = Depends(_require_sop_user),
):
    """Transition pre-approval review stage while strictly preserving non-auto-approval guard."""
    row = pg_service.query_one(
        "SELECT id FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")

    pg_service.execute(
        "UPDATE sop_runs SET review_stage = %s, approval_status = %s, auto_approved = FALSE, updated_at = NOW() "
        "WHERE id = %s AND user_id = %s",
        (req.review_stage, sop_service.APPROVAL_STATUS_DRAFT, run_id, str(current_user["id"])),
    )
    return {
        "run_id": run_id,
        "review_stage": req.review_stage,
        "approval_status": sop_service.APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
    }


@router.get("/runs/{run_id}/comments")
def list_sop_run_comments(
    run_id: str,
    current_user: dict = Depends(_require_sop_user),
):
    row = pg_service.query_one(
        "SELECT id FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")
    comments = pg_service.query(
        "SELECT id, run_id, section_key, user_id, comment_text, resolved, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        "FROM sop_run_comments WHERE run_id = %s ORDER BY created_at ASC",
        (run_id,),
    )
    return {"comments": comments or []}


@router.post("/runs/{run_id}/comments")
def create_sop_run_comment(
    run_id: str,
    req: SectionCommentCreateRequest,
    current_user: dict = Depends(_require_sop_user),
):
    row = pg_service.query_one(
        "SELECT id FROM sop_runs WHERE id = %s AND user_id = %s",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat SOP tidak ditemukan.")
    comment_id = str(uuid.uuid4())
    pg_service.execute(
        "INSERT INTO sop_run_comments (id, run_id, section_key, user_id, comment_text, resolved) "
        "VALUES (%s, %s, %s, %s, %s, FALSE)",
        (comment_id, run_id, req.section_key.strip(), str(current_user["id"]), req.comment_text.strip()),
    )
    return {
        "id": comment_id,
        "run_id": run_id,
        "section_key": req.section_key.strip(),
        "user_id": str(current_user["id"]),
        "comment_text": req.comment_text.strip(),
        "resolved": False,
    }


@router.patch("/comments/{comment_id}")
def resolve_sop_run_comment(
    comment_id: str,
    req: SectionCommentResolveRequest,
    current_user: dict = Depends(_require_sop_user),
):
    row = pg_service.query_one(
        "SELECT c.id FROM sop_run_comments c "
        "JOIN sop_runs r ON r.id = c.run_id "
        "WHERE c.id = %s AND r.user_id = %s",
        (comment_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Komentar tidak ditemukan.")
    pg_service.execute(
        "UPDATE sop_run_comments SET resolved = %s WHERE id = %s",
        (req.resolved, comment_id),
    )
    return {"id": comment_id, "resolved": req.resolved}
