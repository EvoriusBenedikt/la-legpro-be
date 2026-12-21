"""Tenant Playbook Overrides, Golden Templates, Regulatory Packs, Retention & PII Redaction Router."""

from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from pydantic import BaseModel

from auth import require_role
from services.db_service import log_audit
from services.tenant_policy_service import (
    add_golden_template,
    delete_golden_template,
    get_tenant_playbook,
    get_tenant_policies,
    run_tenant_purge,
    update_tenant_policies,
    upsert_rule_override,
)
from services.tenant_service import resolve_admin_tenant

router = APIRouter(prefix="/api/admin/policies", tags=["tenant-policies"])


class RuleOverrideRequest(BaseModel):
    enabled: bool = True
    risk_level: str = "medium"
    notes: str = ""


class GoldenTemplateJsonRequest(BaseModel):
    name: str
    contract_type: Optional[str] = None
    filename: str = "template.txt"
    extracted_text: str = ""


class TenantPoliciesUpdateRequest(BaseModel):
    active_regulatory_packs: list[str] = ["general_corporate", "data_privacy_it"]
    auto_purge_enabled: bool = False
    auto_purge_days: int = 90
    pii_masking_enabled: bool = False
    pii_mask_id_numbers: bool = True
    pii_mask_bank_details: bool = True
    pii_mask_person_names: bool = True
    pii_mask_contact_info: bool = True


@router.get("/playbook")
def api_get_playbook(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    data = get_tenant_playbook(tenant["id"])
    data["company"] = {"id": tenant["id"], "name": tenant["name"], "slug": tenant["slug"]}
    return data


@router.put("/playbook/rules/{rule_key}")
def api_update_rule_override(
    rule_key: str,
    body: RuleOverrideRequest,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    res = upsert_rule_override(
        tenant["id"],
        rule_key,
        enabled=body.enabled,
        risk_level=body.risk_level,
        notes=body.notes,
        actor_id=current_user["id"],
    )
    log_audit(
        current_user["id"],
        "UPDATE_RULE_OVERRIDE",
        rule_key,
        f"enabled={body.enabled} risk_level={body.risk_level}",
        company_id=tenant["id"],
    )
    return res


@router.post("/playbook/templates")
async def api_upload_golden_template(
    name: str = Form(...),
    contract_type: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    extracted_text: str = Form(""),
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    filename = file.filename if file and file.filename else f"{name.strip().replace(' ', '_')}.txt"
    text_content = extracted_text
    if file is not None:
        raw_bytes = await file.read()
        if not text_content:
            lower_name = (filename or "").lower()
            try:
                if lower_name.endswith(".pdf"):
                    import fitz
                    doc = fitz.open(stream=raw_bytes, filetype="pdf")
                    try:
                        text_content = "\n\n".join(
                            (doc.load_page(i).get_text("text") or "") for i in range(len(doc))
                        )
                    finally:
                        doc.close()
                elif lower_name.endswith(".docx"):
                    import io
                    from docx import Document
                    doc = Document(io.BytesIO(raw_bytes))
                    parts = [p.text for p in doc.paragraphs if p.text.strip()]
                    for tbl in doc.tables:
                        for row in tbl.rows:
                            cells = [c.text.strip() for c in row.cells if c.text.strip()]
                            if cells:
                                parts.append(" | ".join(cells))
                    text_content = "\n".join(parts)
                else:
                    text_content = raw_bytes.decode("utf-8", errors="ignore")
            except Exception:
                text_content = raw_bytes.decode("utf-8", errors="ignore")
            text_content = text_content.replace("\x00", "")[:50000]
    res = add_golden_template(
        tenant["id"],
        name=name,
        contract_type=contract_type,
        filename=filename,
        extracted_text=text_content,
        actor_id=current_user["id"],
    )
    log_audit(
        current_user["id"],
        "ADD_GOLDEN_TEMPLATE",
        res["id"],
        f"name={name} filename={filename}",
        company_id=tenant["id"],
    )
    return res


@router.delete("/playbook/templates/{template_id}")
def api_delete_golden_template(
    template_id: str,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    delete_golden_template(tenant["id"], template_id)
    log_audit(
        current_user["id"],
        "DELETE_GOLDEN_TEMPLATE",
        template_id,
        "",
        company_id=tenant["id"],
    )
    return {"status": "deleted", "id": template_id}


@router.get("/settings")
def api_get_policy_settings(
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    data = get_tenant_policies(tenant["id"])
    data["company"] = {"id": tenant["id"], "name": tenant["name"], "slug": tenant["slug"]}
    return data


@router.put("/settings")
def api_update_policy_settings(
    body: TenantPoliciesUpdateRequest,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    res = update_tenant_policies(tenant["id"], body.model_dump(), current_user["id"])
    log_audit(
        current_user["id"],
        "UPDATE_TENANT_POLICIES",
        tenant["id"],
        f"packs={','.join(body.active_regulatory_packs)} purge={body.auto_purge_enabled}:{body.auto_purge_days}d pii={body.pii_masking_enabled}",
        company_id=tenant["id"],
    )
    return res


@router.post("/retention/purge-now")
def api_run_purge_now(
    request: Request,
    company_slug: Optional[str] = Query(None),
    current_user: dict = Depends(require_role("admin")),
):
    tenant = resolve_admin_tenant(company_slug, current_user)
    res = run_tenant_purge(tenant["id"], current_user["id"])
    log_audit(
        current_user["id"],
        "RUN_TENANT_PURGE",
        tenant["id"],
        f"purged_count={res['purged_count']} cutoff_days={res['cutoff_days']}",
        company_id=tenant["id"],
    )
    return res
