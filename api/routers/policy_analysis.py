"""Router for internal policy conflict, duplication & regulatory impact analysis (Cases 13-17)."""
from __future__ import annotations

import json
import uuid
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

import auth
from services import pg_service, policy_conflict_service, policy_impact_service, rate_limit
from services.db_service import log_audit

router = APIRouter(prefix="/api/policy-analysis", tags=["policy-analysis"])


class InlinePolicyDocument(BaseModel):
    doc_id: str
    title: str
    text: str = ""
    hierarchy: Optional[str] = None
    status: Optional[str] = "berlaku"
    effective_date: Optional[str] = None
    source_ref: Optional[str] = None
    provisions: Optional[List[dict[str, Any]]] = None


class ConflictAnalysisRequest(BaseModel):
    source_refs: Optional[List[str]] = None
    report_id: Optional[str] = None
    documents: Optional[List[InlinePolicyDocument]] = None
    similarity_threshold: float = Field(default=0.55, ge=0.0, le=1.0)


class ImpactAnalysisRequest(BaseModel):
    prompt_query: str = ""
    regulation_id: Optional[int | str] = None
    regulation_text: Optional[str] = None
    regulation_title: Optional[str] = None
    report_id: Optional[str] = None
    internal_docs: Optional[List[dict[str, Any]]] = None


def _ensure_non_admin(current_user: dict) -> None:
    if (current_user.get("role") or "pengguna").lower() == "admin":
        raise HTTPException(
            status_code=403,
            detail="Admin sistem tidak memiliki kewenangan untuk mengakses analisis kebijakan internal.",
        )


def _save_run(
    run_id: str,
    user_id: str,
    report_id: str | None,
    analysis_type: str,
    input_summary: dict[str, Any],
    result_json: dict[str, Any],
) -> None:
    try:
        pg_service.execute(
            "INSERT INTO policy_analysis_runs (id, user_id, report_id, analysis_type, input_summary, result_json) "
            "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb)",
            (
                run_id,
                str(user_id),
                report_id,
                analysis_type,
                json.dumps(input_summary, ensure_ascii=False),
                json.dumps(result_json, ensure_ascii=False),
            ),
        )
    except Exception as exc:
        print(f"Warning: failed to persist policy_analysis_runs ({run_id}): {exc}")


@router.post("/conflicts")
async def analyze_policy_conflicts(
    req: ConflictAnalysisRequest,
    current_user: dict = Depends(rate_limit.llm_rate_limit("policy_analysis")),
):
    """Run Cases 13-16 conflict, duplication & scope disambiguation analysis."""
    _ensure_non_admin(current_user)

    if req.documents is not None:
        if len(req.documents) < 2:
            raise HTTPException(
                status_code=400,
                detail="Minimal 2 dokumen kebijakan diperlukan untuk analisis konflik dan duplikasi.",
            )
        docs_payload = [d.model_dump() for d in req.documents]
    else:
        if not req.source_refs and not req.report_id:
            raise HTTPException(
                status_code=400,
                detail="Sertakan minimal 2 source_refs, report_id, atau daftar documents.",
            )
        docs_payload = None

    user_id = str(current_user["id"])
    result = await run_in_threadpool(
        policy_conflict_service.analyze_policies,
        documents=docs_payload,
        source_refs=req.source_refs,
        user_id=user_id,
        report_id=req.report_id,
        similarity_threshold=req.similarity_threshold,
    )

    run_id = f"pa_{uuid.uuid4().hex[:12]}"
    input_summary = {
        "source_refs": req.source_refs or [],
        "report_id": req.report_id,
        "document_count": len(result.get("documents", [])),
    }
    await run_in_threadpool(
        _save_run,
        run_id,
        user_id,
        req.report_id,
        "conflict_duplication",
        input_summary,
        result,
    )
    log_audit(
        user_id,
        "POLICY_CONFLICT_ANALYSIS",
        run_id,
        f"docs={input_summary['document_count']}",
    )

    return {
        "run_id": run_id,
        "analysis_type": "conflict_duplication",
        **result,
    }


@router.post("/impact")
async def analyze_regulatory_impact(
    req: ImpactAnalysisRequest,
    current_user: dict = Depends(rate_limit.llm_rate_limit("policy_analysis")),
):
    """Run Case 17 corpus-wide regulatory change impact analysis."""
    _ensure_non_admin(current_user)

    if not (req.prompt_query or "").strip() and req.regulation_id is None and not (req.regulation_text or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Sertakan prompt_query, regulation_id, atau regulation_text.",
        )

    user_id = str(current_user["id"])
    result = await run_in_threadpool(
        policy_impact_service.run_impact_analysis,
        prompt_query=req.prompt_query,
        regulation_id=req.regulation_id,
        regulation_text=req.regulation_text,
        regulation_title=req.regulation_title,
        user_id=user_id,
        report_id=req.report_id,
        internal_docs=req.internal_docs,
    )

    run_id = f"pa_{uuid.uuid4().hex[:12]}"
    input_summary = {
        "prompt_query": (req.prompt_query or "")[:200],
        "regulation_id": req.regulation_id,
        "regulation_title": req.regulation_title,
        "report_id": req.report_id,
    }
    await run_in_threadpool(
        _save_run,
        run_id,
        user_id,
        req.report_id,
        "impact_analysis",
        input_summary,
        result,
    )
    log_audit(
        user_id,
        "POLICY_IMPACT_ANALYSIS",
        run_id,
        f"impacted={result.get('summary', {}).get('impacted_count', 0)}",
    )

    return {
        "run_id": run_id,
        "analysis_type": "impact_analysis",
        **result,
    }


@router.get("/runs")
async def list_policy_analysis_runs(
    limit: int = 20,
    current_user: dict = Depends(auth.get_current_user),
):
    """List saved policy analysis runs for the current user."""
    _ensure_non_admin(current_user)
    safe_limit = max(1, min(limit, 100))
    rows = pg_service.query(
        "SELECT id, report_id, analysis_type, input_summary, created_at "
        "FROM policy_analysis_runs "
        "WHERE user_id = %s::text "
        "ORDER BY created_at DESC "
        "LIMIT %s",
        (str(current_user["id"]), safe_limit),
    )
    return {"runs": rows}


@router.get("/runs/{run_id}")
async def get_policy_analysis_run(
    run_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    """Fetch a single saved policy analysis run for the current user."""
    _ensure_non_admin(current_user)
    row = pg_service.query_one(
        "SELECT id, report_id, analysis_type, input_summary, result_json, created_at "
        "FROM policy_analysis_runs "
        "WHERE id = %s AND user_id = %s::text",
        (run_id, str(current_user["id"])),
    )
    if not row:
        raise HTTPException(status_code=404, detail="Riwayat analisis kebijakan tidak ditemukan.")
    return row
