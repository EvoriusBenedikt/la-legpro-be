"""SOP Studio API router for Category 2 (Cases 8-12)."""
from __future__ import annotations

import io
import json
import os
import re
import uuid
import zipfile
from typing import Any, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import auth
from services import pg_service, qa_audit_service, rate_limit, sop_service
from services.llm_client import track_llm_usage
from services.sop_template_engine import (
    export_compliance_matrix_docx,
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


class SopDraftRequest(BaseModel):
    prompt: str = Field(..., min_length=3)
    reg_ids: list[str] = Field(default_factory=list)
    regulation_texts: list[TextSourceItem] = Field(default_factory=list)
    example_sop_text: Optional[str] = None
    template_id: Optional[str] = None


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
    """Extract plain text from uploaded .docx/.txt/.md for SOP Studio inputs."""
    filename = os.path.basename(file.filename or "")
    ext = os.path.splitext(filename)[1].lower()
    if ext not in {".docx", ".txt", ".md"}:
        raise HTTPException(status_code=415, detail="Gunakan file .docx, .txt, atau .md.")
    raw = await file.read()
    if len(raw) > MAX_DOCX_BYTES:
        raise HTTPException(status_code=413, detail="Ukuran file maksimal 20MB.")

    if ext == ".docx":
        if not _is_valid_docx_bytes(raw):
            raise HTTPException(status_code=400, detail="File .docx tidak valid.")
        import tempfile
        with tempfile.NamedTemporaryFile(suffix=".docx", delete=False) as tmp:
            tmp.write(raw)
            tmp_path = tmp.name
        try:
            sections = await run_in_threadpool(extract_docx_sections, tmp_path, True)
            text = "\n\n".join(s["raw"] for s in sections)
        finally:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    else:
        text = raw.decode("utf-8", errors="replace")

    return {"filename": filename, "text": text}


# ── Cases 8-12 Pipeline Endpoints ─────────────────────────────────────────────

@router.post("/draft")
async def create_sop_draft(
    req: SopDraftRequest,
    current_user: dict = Depends(_require_sop_user),
    _rl: dict = Depends(rate_limit.llm_rate_limit("sop")),
):
    template_structure = None
    if req.template_id:
        tpl = pg_service.query_one(
            "SELECT structure_json FROM sop_templates WHERE id = %s AND (user_id = %s OR user_id = 'global')",
            (req.template_id, str(current_user["id"])),
        )
        if tpl:
            template_structure = tpl.get("structure_json")

    def _run():
        with track_llm_usage() as usage:
            res = sop_service.generate_sop_draft(
                prompt=req.prompt,
                reg_ids=req.reg_ids,
                regulation_texts=[r.model_dump() for r in req.regulation_texts],
                example_sop_text=req.example_sop_text,
                template_structure=template_structure,
                current_user=current_user,
            )
            return res, usage

    result, usage = await run_in_threadpool(_run)
    run_id = _save_sop_run(
        user_id=str(current_user["id"]),
        mode="draft",
        title=result.get("title") or "Draft SOP",
        input_meta={"reg_ids": req.reg_ids, "template_id": req.template_id},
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
def list_sop_runs(current_user: dict = Depends(_require_sop_user)):
    rows = pg_service.query(
        "SELECT id, mode, title, approval_status, auto_approved, "
        "to_char(created_at, 'YYYY-MM-DD HH24:MI:SS') AS created_at "
        "FROM sop_runs WHERE user_id = %s ORDER BY created_at DESC LIMIT 50",
        (str(current_user["id"]),),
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
async def export_sop_run_docx(run_id: str, current_user: dict = Depends(_require_sop_user)):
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

    if mode == "compliance_matrix":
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
