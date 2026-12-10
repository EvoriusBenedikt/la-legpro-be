"""Lembar Pemeriksaan (Inspection Sheet) API routes (Prepare -> Export DOCX / PDF)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse, Response

import auth
from models.inspection_sheet import (
    ExportInspectionSheetRequest,
    InspectionSheetPayload,
    PrepareInspectionSheetRequest,
    SaveInspectionSheetRequest,
)
from models.summary_report import SummaryReportPayload
from routers.summary_reports import _verify_doc_access
from services import pg_service
from services.db_service import log_audit
from services.inspection_sheet_builder import build_inspection_sheet_payload
from services.inspection_sheet_docx import render_lp_docx
from services.inspection_sheet_pdf import render_lp_pdf
from services.summary_report_builder import (
    build_summary_report_job,
    compute_analysis_version,
)

router = APIRouter(prefix="/api", tags=["inspection-sheets"])


def _serialize_prepare_response(summary_id: str, lp: InspectionSheetPayload) -> dict:
    return {
        "status": "ready",
        "summary_id": summary_id,
        "perihal": lp.perihal,
        "para_pihak": lp.para_pihak,
        "nomor": lp.nomor,
        "tanggal": lp.tanggal,
        "pemohon": lp.pemohon,
        "keterangan": lp.keterangan,
        "konfirmasi_user": lp.konfirmasi_user,
        "signature_status": lp.signature_status,
        "signature_detail": lp.signature_detail,
        "persetujuan": [p.model_dump() for p in lp.persetujuan],
        "mengetahui": lp.mengetahui.model_dump(),
        "catatan_tambahan": lp.catatan_tambahan,
        "signoff": lp.signoff.model_dump(),
        "is_edited": lp.is_edited,
        "risk_row_count": len(lp.rows),
        "rows": [r.model_dump() for r in lp.rows],
    }


@router.post("/workspaces/{report_id}/documents/{doc_id}/inspection-sheet/prepare")
async def prepare_inspection_sheet(
    report_id: str,
    doc_id: str,
    req: PrepareInspectionSheetRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)

    if not doc_row.get("results_json"):
        raise HTTPException(
            status_code=409,
            detail="Analisis dokumen belum selesai. Harap tunggu hingga analisis selesai.",
        )

    analysis_version = compute_analysis_version(doc_row)
    existing = pg_service.query_one(
        "SELECT id, status, payload_json, lp_payload_json FROM contract_summary_reports "
        "WHERE document_id = %s AND analysis_version = %s AND language = 'id'",
        (doc_id, analysis_version),
    )

    if existing and not req.force_regenerate:
        if existing["status"] == "ready":
            raw_lp = existing.get("lp_payload_json")
            if raw_lp:
                lp_dict = json.loads(raw_lp) if isinstance(raw_lp, str) else raw_lp
                lp = InspectionSheetPayload.model_validate(lp_dict)
                lp.is_edited = True
                return _serialize_prepare_response(existing["id"], lp)

            if existing.get("payload_json"):
                raw_payload = existing["payload_json"]
                parsed_dict = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
                summary_payload = SummaryReportPayload.model_validate(parsed_dict)
                lp = await asyncio.to_thread(
                    build_inspection_sheet_payload,
                    doc_row,
                    summary_payload,
                    None,
                    None,
                    True,
                )
                return _serialize_prepare_response(existing["id"], lp)
        if existing["status"] == "generating":
            return JSONResponse(
                status_code=202,
                content={"status": "generating", "summary_id": existing["id"]},
            )

    summary_id = existing["id"] if existing else str(uuid.uuid4())
    if existing:
        pg_service.execute(
            "UPDATE contract_summary_reports "
            "SET status = 'generating', payload_json = NULL, lp_payload_json = NULL, pdf_object_key = NULL, "
            "error_message = NULL, created_by = %s, updated_at = now() "
            "WHERE id = %s",
            (uid, summary_id),
        )
    else:
        pg_service.execute(
            "INSERT INTO contract_summary_reports "
            "(id, report_id, document_id, analysis_version, language, status, created_by) "
            "VALUES (%s, %s, %s, %s, 'id', 'generating', %s)",
            (summary_id, report_id, doc_id, analysis_version, uid),
        )

    background_tasks.add_task(build_summary_report_job, summary_id, report_id, doc_id, uid, "id")
    return JSONResponse(
        status_code=202,
        content={"status": "generating", "summary_id": summary_id},
    )


@router.put("/workspaces/{report_id}/documents/{doc_id}/inspection-sheet")
async def save_inspection_sheet(
    report_id: str,
    doc_id: str,
    req: SaveInspectionSheetRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)
    analysis_version = compute_analysis_version(doc_row)

    existing = pg_service.query_one(
        "SELECT id, status FROM contract_summary_reports "
        "WHERE document_id = %s AND analysis_version = %s AND language = 'id'",
        (doc_id, analysis_version),
    )
    if not existing or existing["status"] != "ready":
        raise HTTPException(
            status_code=409,
            detail="Data Lembar Pemeriksaan belum siap untuk disimpan.",
        )

    lp = InspectionSheetPayload(
        perihal=req.perihal,
        para_pihak=req.para_pihak,
        nomor=req.nomor,
        tanggal=req.tanggal,
        pemohon=req.pemohon,
        keterangan=req.keterangan,
        konfirmasi_user=req.konfirmasi_user,
        persetujuan=req.persetujuan,
        mengetahui=req.mengetahui,
        rows=req.rows,
        catatan_tambahan=req.catatan_tambahan,
        signoff=req.signoff,
        is_edited=True,
    )
    pg_service.execute(
        "UPDATE contract_summary_reports SET lp_payload_json = %s, updated_at = now() WHERE id = %s",
        (lp.model_dump_json(), existing["id"]),
    )
    return {
        "status": "saved",
        "is_edited": True,
        "risk_row_count": len(lp.rows),
    }


@router.post("/workspaces/{report_id}/documents/{doc_id}/inspection-sheet/export")
async def export_inspection_sheet(
    report_id: str,
    doc_id: str,
    req: ExportInspectionSheetRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)
    analysis_version = compute_analysis_version(doc_row)

    row = pg_service.query_one(
        "SELECT id, status, payload_json, lp_payload_json FROM contract_summary_reports "
        "WHERE document_id = %s AND analysis_version = %s AND language = 'id'",
        (doc_id, analysis_version),
    )
    if not row or row["status"] != "ready" or (not row.get("payload_json") and not row.get("lp_payload_json")):
        raise HTTPException(
            status_code=409,
            detail="Data Lembar Pemeriksaan belum siap. Silakan siapkan ulang.",
        )

    raw_lp = row.get("lp_payload_json")
    if raw_lp:
        lp_dict = json.loads(raw_lp) if isinstance(raw_lp, str) else raw_lp
        lp_payload = InspectionSheetPayload.model_validate(lp_dict)
        if req.nomor and req.nomor.strip():
            lp_payload.nomor = req.nomor.strip()
        if req.pemohon and req.pemohon.strip():
            pem = req.pemohon.strip()
            lp_payload.pemohon = pem if pem.lower().startswith("divisi/bagian") else f"Divisi/Bagian: {pem}"
    else:
        raw_payload = row["payload_json"]
        parsed_dict = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        summary_payload = SummaryReportPayload.model_validate(parsed_dict)

        lp_payload = await asyncio.to_thread(
            build_inspection_sheet_payload,
            doc_row,
            summary_payload,
            req.nomor,
            req.pemohon,
            True,
        )

    if req.format == "pdf":
        file_bytes = await asyncio.to_thread(render_lp_pdf, lp_payload)
        media_type = "application/pdf"
        ext = "pdf"
    else:
        file_bytes = await asyncio.to_thread(render_lp_docx, lp_payload)
        media_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        ext = "docx"

    log_audit(
        user_id=uid,
        action_type="inspection_sheet_exported",
        resource_id=doc_id,
        details=json.dumps(
            {
                "report_id": report_id,
                "format": req.format,
                "nomor": lp_payload.nomor,
                "pemohon": lp_payload.pemohon,
                "risk_rows": len(lp_payload.rows),
            }
        ),
    )

    filename = str(doc_row.get("filename") or "Contract")
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(filename)[0]).strip("_") or "Contract"
    return Response(
        content=file_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{safe_base}_Lembar_Pemeriksaan.{ext}"'
        },
    )
