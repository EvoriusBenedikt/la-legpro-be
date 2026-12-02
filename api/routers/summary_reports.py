"""On-demand Contract Summary Report API routes (Generate JSON -> Cache -> Render PDF)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from fastapi.responses import JSONResponse, Response

import auth
from models.summary_report import (
    CreateSummaryReportRequest,
    RenderSummaryPdfRequest,
    SummaryReportPayload,
)
from services import pg_service
from services.db_service import log_audit
from services.summary_pdf_renderer import get_or_render_cached_pdf
from services.summary_report_builder import (
    build_summary_report_job,
    compute_analysis_version,
)

router = APIRouter(prefix="/api", tags=["summary-reports"])


def _verify_doc_access(report_id: str, doc_id: str, user_id: str) -> dict[str, Any]:
    """Verify the user owns or collaborates on the workspace containing doc_id."""
    row = pg_service.query_one(
        "SELECT id, user_id, notebook_id, filename, company_name, results_json, "
        "to_char(expiration_date, 'YYYY-MM-DD') AS expiration_date "
        "FROM compliance_history "
        "WHERE id = %s "
        "AND (COALESCE(notebook_id, id) = %s OR id = %s) "
        "AND (user_id = %s OR EXISTS ("
        "  SELECT 1 FROM workspace_collaborators wc "
        "  WHERE wc.notebook_id = COALESCE(compliance_history.notebook_id, compliance_history.id) "
        "  AND wc.user_id = %s"
        "))",
        (doc_id, report_id, report_id, str(user_id), str(user_id)),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Document or workspace not found")
    return row


@router.post("/workspaces/{report_id}/documents/{doc_id}/summary-report")
async def create_or_get_summary_report(
    report_id: str,
    doc_id: str,
    req: CreateSummaryReportRequest,
    background_tasks: BackgroundTasks,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)
    analysis_version = compute_analysis_version(doc_row)

    existing = pg_service.query_one(
        "SELECT id, status, analysis_version FROM contract_summary_reports "
        "WHERE document_id = %s AND analysis_version = %s AND language = %s",
        (doc_id, analysis_version, req.language),
    )

    if existing and not req.force_regenerate:
        if existing["status"] == "ready":
            return {
                "summary_id": existing["id"],
                "status": "ready",
                "cached": True,
                "analysis_version": analysis_version,
                "stale_available": False,
            }
        if existing["status"] == "generating":
            return JSONResponse(
                status_code=202,
                content={
                    "summary_id": existing["id"],
                    "status": "generating",
                    "cached": False,
                    "analysis_version": analysis_version,
                },
            )

    summary_id = existing["id"] if existing else str(uuid.uuid4())
    if existing:
        pg_service.execute(
            "UPDATE contract_summary_reports "
            "SET status = 'generating', payload_json = NULL, pdf_object_key = NULL, "
            "error_message = NULL, created_by = %s, updated_at = now() "
            "WHERE id = %s",
            (uid, summary_id),
        )
    else:
        pg_service.execute(
            "INSERT INTO contract_summary_reports "
            "(id, report_id, document_id, analysis_version, language, status, created_by) "
            "VALUES (%s, %s, %s, %s, %s, 'generating', %s)",
            (summary_id, report_id, doc_id, analysis_version, req.language, uid),
        )

    background_tasks.add_task(build_summary_report_job, summary_id, report_id, doc_id, uid, req.language)
    return JSONResponse(
        status_code=202,
        content={
            "summary_id": summary_id,
            "status": "generating",
            "cached": False,
            "analysis_version": analysis_version,
        },
    )


@router.get("/workspaces/{report_id}/documents/{doc_id}/summary-report/{summary_id}")
async def get_summary_report_status(
    report_id: str,
    doc_id: str,
    summary_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)
    current_version = compute_analysis_version(doc_row)

    row = pg_service.query_one(
        "SELECT id, status, language, analysis_version, payload_json, error_message "
        "FROM contract_summary_reports "
        "WHERE id = %s AND document_id = %s",
        (summary_id, doc_id),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Summary report not found")

    counts = {
        "clauses": 0,
        "high_risk": 0,
        "medium_risk": 0,
        "low_risk": 0,
        "missing_clauses": 0,
        "deadlines": 0,
    }
    raw_payload = row.get("payload_json")
    if raw_payload:
        p = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
        if isinstance(p, dict):
            rs = p.get("risk_summary") or {}
            counts = {
                "clauses": len(p.get("clause_matrix") or []),
                "high_risk": len(rs.get("high_risk") or []),
                "medium_risk": len(rs.get("medium_risk") or []),
                "low_risk": len(rs.get("low_risk") or []),
                "missing_clauses": len(rs.get("missing_mandatory_clauses") or []),
                "deadlines": len(p.get("deadlines_milestones") or []),
            }

    return {
        "summary_id": row["id"],
        "status": row["status"],
        "language": row["language"],
        "analysis_version": row["analysis_version"],
        "stale_available": row["analysis_version"] != current_version,
        "error_message": row.get("error_message"),
        "counts": counts,
    }


@router.post("/workspaces/{report_id}/documents/{doc_id}/summary-report/{summary_id}/pdf")
async def export_summary_report_pdf(
    report_id: str,
    doc_id: str,
    summary_id: str,
    req: RenderSummaryPdfRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    uid = str(current_user["id"])
    doc_row = _verify_doc_access(report_id, doc_id, uid)

    row = pg_service.query_one(
        "SELECT id, status, language, payload_json, pdf_object_key "
        "FROM contract_summary_reports "
        "WHERE id = %s AND document_id = %s",
        (summary_id, doc_id),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Summary report not found")
    if row["status"] != "ready" or not row.get("payload_json"):
        raise HTTPException(status_code=409, detail="Summary report is not ready yet")

    raw_payload = row["payload_json"]
    parsed_dict = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    payload = SummaryReportPayload.model_validate(parsed_dict)

    pdf_bytes, rel_key = await asyncio.to_thread(
        get_or_render_cached_pdf,
        report_id,
        doc_id,
        summary_id,
        payload,
        row["language"],
        req.include_sections,
        req.prepared_by,
        req.reviewer_name,
    )

    if row.get("pdf_object_key") != rel_key:
        pg_service.execute(
            "UPDATE contract_summary_reports SET pdf_object_key = %s, updated_at = now() WHERE id = %s",
            (rel_key, summary_id),
        )

    log_audit(
        user_id=uid,
        action_type="summary_report_exported",
        resource_id=doc_id,
        details=json.dumps(
            {
                "report_id": report_id,
                "summary_id": summary_id,
                "language": row["language"],
                "include_sections": req.include_sections,
            }
        ),
    )

    filename = str(doc_row.get("filename") or "Contract")
    safe_base = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.splitext(filename)[0]).strip("_") or "Contract"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_base}_Summary_Report.pdf"'},
    )
