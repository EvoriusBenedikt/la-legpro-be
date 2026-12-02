"""REST API router for Legal Team Custom Rules / Playbook."""

from __future__ import annotations

import io
from typing import List, Literal, Optional

import auth
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from services import custom_rules, pg_service

router = APIRouter(prefix="/api/custom-rules", tags=["custom_rules"])


class RuleCreateRequest(BaseModel):
    scope: Literal["global", "workspace", "document"] = "global"
    scope_id: Optional[str] = None
    title: str = Field(..., min_length=1, max_length=160)
    category: str = Field(default="General", max_length=80)
    rule_text: str = Field(..., min_length=1, max_length=4000)
    severity: Literal["FATAL", "BERESIKO"] = "BERESIKO"
    preferred_fallback: Optional[str] = Field(default=None, max_length=4000)
    is_active: bool = True


class RuleBulkCreateRequest(BaseModel):
    scope: Literal["global", "workspace", "document"] = "global"
    scope_id: Optional[str] = None
    rules: List[RuleCreateRequest]


class RuleUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=160)
    category: Optional[str] = Field(default=None, max_length=80)
    rule_text: Optional[str] = Field(default=None, min_length=1, max_length=4000)
    severity: Optional[Literal["FATAL", "BERESIKO"]] = None
    preferred_fallback: Optional[str] = Field(default=None, max_length=4000)
    is_active: Optional[bool] = None


def _actor_name(user: dict) -> str:
    return (
        user.get("full_name")
        or user.get("username")
        or user.get("email")
        or str(user.get("id") or "User")
    )


@router.get("")
def get_rules(
    scope: Optional[Literal["global", "workspace", "document"]] = Query(default=None),
    scope_id: Optional[str] = Query(default=None),
    active_only: bool = Query(default=False),
    current_user: dict = Depends(auth.get_current_user),
):
    return {
        "rules": custom_rules.list_rules(scope=scope, scope_id=scope_id, active_only=active_only),
        "categories": custom_rules.RULE_CATEGORIES,
    }


@router.get("/effective")
def get_effective_rules(
    workspace_id: Optional[str] = Query(default=None),
    report_id: Optional[str] = Query(default=None),
    current_user: dict = Depends(auth.get_current_user),
):
    rules = custom_rules.get_effective_rules(workspace_id=workspace_id, report_id=report_id)
    latest_updated_at = custom_rules.get_latest_rules_updated_at(
        workspace_id=workspace_id, report_id=report_id
    )
    return {
        "rules": rules,
        "count": len(rules),
        "latest_updated_at": latest_updated_at,
    }


@router.get("/scopes")
def list_available_scopes(current_user: dict = Depends(auth.get_current_user)):
    """Return workspaces (notebooks) and documents (reports) for the Settings scope selector."""
    workspaces = []
    documents = []
    try:
        ws_rows = pg_service.query(
            """
            SELECT id, name
            FROM notebooks
            ORDER BY updated_at DESC NULLS LAST, created_at DESC NULLS LAST
            LIMIT 100
            """
        )
        workspaces = [{"id": r["id"], "name": r["name"]} for r in (ws_rows or [])]
    except Exception:
        pass

    try:
        doc_rows = pg_service.query(
            """
            SELECT id, filename, notebook_id
            FROM compliance_history
            ORDER BY created_at DESC NULLS LAST
            LIMIT 150
            """
        )
        documents = [
            {"id": r["id"], "filename": r["filename"], "workspace_id": r.get("notebook_id")}
            for r in (doc_rows or [])
        ]
    except Exception:
        pass

    return {"workspaces": workspaces, "documents": documents}


@router.post("")
def create_rule(
    req: RuleCreateRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    if req.scope in ("workspace", "document") and not req.scope_id:
        raise HTTPException(status_code=400, detail=f"scope_id is required for {req.scope} scope")
    rule = custom_rules.create_rule(
        scope=req.scope,
        scope_id=req.scope_id,
        title=req.title,
        category=req.category,
        rule_text=req.rule_text,
        severity=req.severity,
        preferred_fallback=req.preferred_fallback,
        is_active=req.is_active,
        actor_id=str(current_user["id"]),
        actor_name=_actor_name(current_user),
    )
    return {"rule": rule}


@router.post("/bulk")
def bulk_create_rules(
    req: RuleBulkCreateRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    if req.scope in ("workspace", "document") and not req.scope_id:
        raise HTTPException(status_code=400, detail=f"scope_id is required for {req.scope} scope")
    created = []
    actor_id = str(current_user["id"])
    actor_name = _actor_name(current_user)
    for item in req.rules:
        created.append(
            custom_rules.create_rule(
                scope=req.scope,
                scope_id=req.scope_id,
                title=item.title,
                category=item.category,
                rule_text=item.rule_text,
                severity=item.severity,
                preferred_fallback=item.preferred_fallback,
                is_active=item.is_active,
                actor_id=actor_id,
                actor_name=actor_name,
            )
        )
    return {"rules": created, "count": len(created)}


@router.put("/{rule_id}")
def update_rule(
    rule_id: str,
    req: RuleUpdateRequest,
    current_user: dict = Depends(auth.get_current_user),
):
    updated = custom_rules.update_rule(
        rule_id,
        title=req.title,
        category=req.category,
        rule_text=req.rule_text,
        severity=req.severity,
        preferred_fallback=req.preferred_fallback,
        is_active=req.is_active,
        actor_id=str(current_user["id"]),
        actor_name=_actor_name(current_user),
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"rule": updated}


@router.delete("/{rule_id}")
def delete_rule(
    rule_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    ok = custom_rules.delete_rule(
        rule_id,
        actor_id=str(current_user["id"]),
        actor_name=_actor_name(current_user),
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"status": "deleted", "id": rule_id}


@router.get("/{rule_id}/history")
def get_rule_history(
    rule_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    return {"history": custom_rules.get_rule_history(rule_id)}


@router.post("/import-extract")
async def import_extract_rules(
    file: UploadFile = File(...),
    current_user: dict = Depends(auth.get_current_user),
):
    """Extract candidate rules from an uploaded PDF, DOCX, or TXT policy document (does not save)."""
    filename = (file.filename or "").lower()
    raw_bytes = await file.read()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Empty file uploaded")

    text = ""
    try:
        if filename.endswith(".docx"):
            import docx
            doc = docx.Document(io.BytesIO(raw_bytes))
            parts = [p.text for p in doc.paragraphs if p.text.strip()]
            for tbl in doc.tables:
                for row in tbl.rows:
                    row_txt = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
                    if row_txt:
                        parts.append(row_txt)
            text = "\n".join(parts)
        elif filename.endswith(".pdf"):
            import fitz  # PyMuPDF
            pdf = fitz.open(stream=raw_bytes, filetype="pdf")
            text = "\n".join(page.get_text("text") for page in pdf)
            pdf.close()
        else:
            text = raw_bytes.decode("utf-8", errors="ignore")
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to parse document: {e}")

    if not text.strip():
        raise HTTPException(status_code=400, detail="No readable text found in document")

    candidates = custom_rules.extract_rules_from_text(text)
    return {"candidates": candidates, "count": len(candidates)}


@router.post("/recommend-categories")
async def recommend_playbook_categories(
    file: UploadFile = File(...),
    workspace_id: Optional[str] = Form(default=None),
    current_user: dict = Depends(auth.get_current_user),
):
    """Quickly peek at an uploaded contract and recommend which active Playbook categories apply."""
    rules = custom_rules.get_effective_rules(workspace_id=workspace_id or None)
    if not rules:
        return {"categories": [], "total_active_rules": 0}

    filename = (file.filename or "").lower()
    raw_bytes = await file.read()
    text = ""
    if raw_bytes:
        try:
            if filename.endswith(".docx"):
                import docx
                doc = docx.Document(io.BytesIO(raw_bytes))
                parts = [p.text for p in doc.paragraphs if p.text.strip()]
                for tbl in doc.tables[:8]:
                    for row in tbl.rows[:30]:
                        row_txt = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
                        if row_txt:
                            parts.append(row_txt)
                text = "\n".join(parts)[:6000]
            elif filename.endswith(".pdf"):
                import fitz
                pdf = fitz.open(stream=raw_bytes, filetype="pdf")
                parts = []
                for page in pdf[:4]:
                    parts.append(page.get_text("text"))
                pdf.close()
                text = "\n".join(parts)[:6000]
            else:
                text = raw_bytes.decode("utf-8", errors="ignore")[:6000]
        except Exception as e:
            print(f"[CustomRules] recommend-categories parse warning: {e}")

    from fastapi.concurrency import run_in_threadpool
    recommended = await run_in_threadpool(custom_rules.recommend_categories_for_document, text, rules)
    return {"categories": recommended, "total_active_rules": len(rules)}


@router.get("/notifications/unread")
def get_unread_rule_notifications(current_user: dict = Depends(auth.get_current_user)):
    items = custom_rules.get_unread_rule_notifications(str(current_user["id"]))
    return {"notifications": items, "count": len(items)}


@router.post("/notifications/read")
def mark_rule_notifications_read(current_user: dict = Depends(auth.get_current_user)):
    custom_rules.mark_rule_notifications_read(str(current_user["id"]))
    return {"status": "ok"}


@router.get("/report/{report_id}")
def get_report_playbook_results(
    report_id: str,
    current_user: dict = Depends(auth.get_current_user),
):
    """Return Part-2 Legal Playbook evaluation results saved on a compliance report."""
    import json
    row = pg_service.query_one(
        "SELECT results_json FROM compliance_history WHERE id = %s",
        (report_id,),
    )
    if not row:
        return {"playbook_results": []}
    try:
        data = json.loads(row.get("results_json") or "{}")
    except Exception:
        data = {}
    return {"playbook_results": data.get("playbook_results") or []}
