"""Tenant Playbook Overrides, Golden Templates, Regulatory Packs, Retention & PII Policies."""

from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import HTTPException

from services import pg_service

VALID_RISK_LEVELS = ("low", "medium", "high", "blocker")

DEFAULT_COMPLIANCE_RULES: list[dict[str, str]] = [
    {
        "rule_key": "unlimited_liability",
        "title": "Unlimited Liability & Indemnity Cap",
        "category": "Liability",
        "default_risk_level": "high",
        "description": "Flags clauses imposing uncapped financial liability or broad indemnification.",
    },
    {
        "rule_key": "unilateral_termination",
        "title": "Unilateral Termination Without Cause",
        "category": "Termination",
        "default_risk_level": "medium",
        "description": "Checks whether either party can terminate for convenience without reasonable notice.",
    },
    {
        "rule_key": "auto_renewal_trap",
        "title": "Automatic Renewal Lock-In",
        "category": "Term & Renewal",
        "default_risk_level": "medium",
        "description": "Detects evergreen auto-renewal clauses with short opt-out windows.",
    },
    {
        "rule_key": "ip_assignment_gap",
        "title": "Intellectual Property Ownership & Assignment",
        "category": "IP",
        "default_risk_level": "high",
        "description": "Verifies clear foreground/background IP ownership and deliverable licensing.",
    },
    {
        "rule_key": "governing_law_foreign",
        "title": "Foreign Governing Law & Arbitration",
        "category": "Dispute & Law",
        "default_risk_level": "high",
        "description": "Flags non-Indonesian governing law or foreign arbitration seats.",
    },
    {
        "rule_key": "data_localization_pdp",
        "title": "Personal Data Protection & Cross-Border Transfer (UU PDP)",
        "category": "Data Privacy",
        "default_risk_level": "blocker",
        "description": "Checks compliance with Law No. 27/2022 (UU PDP) on data processing and transfers.",
    },
    {
        "rule_key": "sla_penalty_cap",
        "title": "SLA Service Credits & Liquidated Damages",
        "category": "Service Levels",
        "default_risk_level": "medium",
        "description": "Ensures SLA remedies and penalty caps are clearly bounded.",
    },
    {
        "rule_key": "indemnity_asymmetry",
        "title": "Asymmetric Indemnification Obligations",
        "category": "Liability",
        "default_risk_level": "medium",
        "description": "Detects one-sided indemnity obligations favoring the counterparty.",
    },
    {
        "rule_key": "confidentiality_survival",
        "title": "Confidentiality & Post-Termination Survival",
        "category": "Confidentiality",
        "default_risk_level": "low",
        "description": "Checks NDA duration and survival period after contract expiry.",
    },
    {
        "rule_key": "force_majeure_scope",
        "title": "Force Majeure & Notice Requirements",
        "category": "Risk Allocation",
        "default_risk_level": "low",
        "description": "Verifies force majeure definition, notice window, and termination threshold.",
    },
]

REGULATORY_PACKS: list[dict[str, Any]] = [
    {
        "id": "general_corporate",
        "name": "General Corporate & Civil Code",
        "jurisdiction": "ID",
        "authorities": ["KUHPerdata", "UU PT No. 40/2007"],
        "description": "Core Indonesian contract validity, corporate authority, and civil obligations.",
    },
    {
        "id": "data_privacy_it",
        "name": "Data Privacy & Electronic Systems",
        "jurisdiction": "ID",
        "authorities": ["UU PDP No. 27/2022", "UU ITE", "PP 71/2019"],
        "description": "Personal data protection, consent, breach notification, and electronic signatures.",
    },
    {
        "id": "banking_ojk",
        "name": "Banking & Financial Services",
        "jurisdiction": "ID",
        "authorities": ["OJK (POJK)", "Bank Indonesia (PBI/PADG)"],
        "description": "IT outsourcing, cloud risk management, payment systems, and financial compliance.",
    },
    {
        "id": "procurement_pbj",
        "name": "Procurement & B2B/BUMN Supply",
        "jurisdiction": "ID",
        "authorities": ["Perpres 16/2018", "BUMN Procurement"],
        "description": "Vendor SLAs, performance bonds, TKDN, and public/enterprise procurement rules.",
    },
    {
        "id": "employment_naker",
        "name": "Employment & Manpower",
        "jurisdiction": "ID",
        "authorities": ["UU Ketenagakerjaan", "UU Cipta Kerja", "PP 35/2021"],
        "description": "PKWT/PKWTT terms, outsourcing, severance, and non-compete enforceability.",
    },
    {
        "id": "telecom_cloud",
        "name": "Telecommunications & Cloud Infrastructure",
        "jurisdiction": "ID",
        "authorities": ["Komdigi / Kominfo", "UU Telekomunikasi"],
        "description": "ISP/network licensing, lawful interception, and domestic hosting requirements.",
    },
    {
        "id": "taxation_customs",
        "name": "Taxation & Withholding (PPh / PPN)",
        "jurisdiction": "ID",
        "authorities": ["UU HPP", "Direktorat Jenderal Pajak"],
        "description": "Cross-border withholding tax, VAT gross-up clauses, and e-Faktur obligations.",
    },
]

VALID_PACK_IDS = {p["id"] for p in REGULATORY_PACKS}


def get_tenant_playbook(company_id: str) -> dict[str, Any]:
    rows = pg_service.query(
        "SELECT rule_key, enabled, risk_level, notes, updated_at "
        "FROM tenant_rule_overrides WHERE company_id = %s",
        (company_id,),
    ) or []
    override_map = {r["rule_key"]: r for r in rows}

    rules: list[dict[str, Any]] = []
    for base in DEFAULT_COMPLIANCE_RULES:
        ov = override_map.get(base["rule_key"])
        rules.append({
            "rule_key": base["rule_key"],
            "title": base["title"],
            "category": base["category"],
            "description": base["description"],
            "default_risk_level": base["default_risk_level"],
            "enabled": bool(ov["enabled"]) if ov is not None else True,
            "risk_level": (ov["risk_level"] if ov and ov.get("risk_level") in VALID_RISK_LEVELS else base["default_risk_level"]),
            "notes": (ov or {}).get("notes") or "",
            "is_overridden": ov is not None,
        })

    templates = pg_service.query(
        "SELECT id, name, contract_type, filename, LENGTH(extracted_text) AS char_count, created_at "
        "FROM tenant_golden_templates WHERE company_id = %s ORDER BY created_at DESC",
        (company_id,),
    ) or []

    return {"rules": rules, "templates": templates}


def upsert_rule_override(
    company_id: str,
    rule_key: str,
    *,
    enabled: bool,
    risk_level: str,
    notes: str,
    actor_id: str,
) -> dict[str, Any]:
    known_keys = {r["rule_key"] for r in DEFAULT_COMPLIANCE_RULES}
    if rule_key not in known_keys:
        raise HTTPException(status_code=404, detail=f"Unknown compliance rule: {rule_key}")
    level = (risk_level or "medium").strip().lower()
    if level not in VALID_RISK_LEVELS:
        raise HTTPException(status_code=400, detail=f"Invalid risk_level: {risk_level}")

    pg_service.execute(
        "INSERT INTO tenant_rule_overrides (company_id, rule_key, enabled, risk_level, notes, updated_by, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, NOW()) "
        "ON CONFLICT (company_id, rule_key) DO UPDATE SET "
        "  enabled = EXCLUDED.enabled, "
        "  risk_level = EXCLUDED.risk_level, "
        "  notes = EXCLUDED.notes, "
        "  updated_by = EXCLUDED.updated_by, "
        "  updated_at = NOW()",
        (company_id, rule_key, bool(enabled), level, notes or "", actor_id),
    )
    return {"rule_key": rule_key, "enabled": bool(enabled), "risk_level": level, "notes": notes or ""}


def add_golden_template(
    company_id: str,
    *,
    name: str,
    contract_type: Optional[str],
    filename: str,
    extracted_text: str,
    actor_id: str,
) -> dict[str, Any]:
    clean_name = (name or "").replace("\x00", "").strip()
    if not clean_name:
        raise HTTPException(status_code=400, detail="Template name is required")
    clean_contract_type = (contract_type or "").replace("\x00", "").strip() or None
    clean_filename = (filename or "").replace("\x00", "")
    clean_text = (extracted_text or "").replace("\x00", "")
    tpl_id = f"gtpl-{uuid.uuid4().hex[:12]}"
    pg_service.execute(
        "INSERT INTO tenant_golden_templates (id, company_id, name, contract_type, filename, extracted_text, uploaded_by) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (tpl_id, company_id, clean_name, clean_contract_type, clean_filename, clean_text, actor_id),
    )
    return {
        "id": tpl_id,
        "name": clean_name,
        "contract_type": clean_contract_type,
        "filename": clean_filename,
        "char_count": len(clean_text),
    }


def delete_golden_template(company_id: str, template_id: str) -> None:
    pg_service.execute(
        "DELETE FROM tenant_golden_templates WHERE id = %s AND company_id = %s",
        (template_id, company_id),
    )


def get_tenant_policies(company_id: str) -> dict[str, Any]:
    row = pg_service.query_one(
        "SELECT active_regulatory_packs, auto_purge_enabled, auto_purge_days, "
        "       pii_masking_enabled, pii_mask_id_numbers, pii_mask_bank_details, "
        "       pii_mask_person_names, pii_mask_contact_info, last_purge_at, last_purge_count "
        "FROM tenant_policies WHERE company_id = %s",
        (company_id,),
    )
    if not row:
        settings = {
            "active_regulatory_packs": ["general_corporate", "data_privacy_it"],
            "auto_purge_enabled": False,
            "auto_purge_days": 90,
            "pii_masking_enabled": False,
            "pii_mask_id_numbers": True,
            "pii_mask_bank_details": True,
            "pii_mask_person_names": True,
            "pii_mask_contact_info": True,
            "last_purge_at": None,
            "last_purge_count": 0,
        }
    else:
        packs = [p for p in (row.get("active_regulatory_packs") or []) if p in VALID_PACK_IDS]
        settings = {
            "active_regulatory_packs": packs,
            "auto_purge_enabled": bool(row.get("auto_purge_enabled", False)),
            "auto_purge_days": int(row.get("auto_purge_days") or 90),
            "pii_masking_enabled": bool(row.get("pii_masking_enabled", False)),
            "pii_mask_id_numbers": bool(row.get("pii_mask_id_numbers", True)),
            "pii_mask_bank_details": bool(row.get("pii_mask_bank_details", True)),
            "pii_mask_person_names": bool(row.get("pii_mask_person_names", True)),
            "pii_mask_contact_info": bool(row.get("pii_mask_contact_info", True)),
            "last_purge_at": str(row["last_purge_at"]) if row.get("last_purge_at") else None,
            "last_purge_count": int(row.get("last_purge_count") or 0),
        }

    return {"settings": settings, "available_packs": REGULATORY_PACKS}


def update_tenant_policies(company_id: str, payload: dict[str, Any], actor_id: str) -> dict[str, Any]:
    packs = [p for p in (payload.get("active_regulatory_packs") or []) if p in VALID_PACK_IDS]
    purge_days = int(payload.get("auto_purge_days", 90))
    if purge_days < 1 or purge_days > 3650:
        raise HTTPException(status_code=400, detail="auto_purge_days must be between 1 and 3650")

    pg_service.execute(
        "INSERT INTO tenant_policies "
        "(company_id, active_regulatory_packs, auto_purge_enabled, auto_purge_days, "
        " pii_masking_enabled, pii_mask_id_numbers, pii_mask_bank_details, "
        " pii_mask_person_names, pii_mask_contact_info, updated_by, updated_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
        "ON CONFLICT (company_id) DO UPDATE SET "
        "  active_regulatory_packs = EXCLUDED.active_regulatory_packs, "
        "  auto_purge_enabled = EXCLUDED.auto_purge_enabled, "
        "  auto_purge_days = EXCLUDED.auto_purge_days, "
        "  pii_masking_enabled = EXCLUDED.pii_masking_enabled, "
        "  pii_mask_id_numbers = EXCLUDED.pii_mask_id_numbers, "
        "  pii_mask_bank_details = EXCLUDED.pii_mask_bank_details, "
        "  pii_mask_person_names = EXCLUDED.pii_mask_person_names, "
        "  pii_mask_contact_info = EXCLUDED.pii_mask_contact_info, "
        "  updated_by = EXCLUDED.updated_by, "
        "  updated_at = NOW()",
        (
            company_id,
            packs,
            bool(payload.get("auto_purge_enabled", False)),
            purge_days,
            bool(payload.get("pii_masking_enabled", False)),
            bool(payload.get("pii_mask_id_numbers", True)),
            bool(payload.get("pii_mask_bank_details", True)),
            bool(payload.get("pii_mask_person_names", True)),
            bool(payload.get("pii_mask_contact_info", True)),
            actor_id,
        ),
    )
    return get_tenant_policies(company_id)


def run_tenant_purge(company_id: str, actor_id: str) -> dict[str, Any]:
    """Purge raw uploaded files & extracted text older than N days for this tenant,
    while preserving compliance_history report metadata and audit_logs."""
    pol = get_tenant_policies(company_id)["settings"]
    days = int(pol["auto_purge_days"] or 90)
    purged_count = 0

    # 1. Clear extracted text & disk files on expired workspace_references for this tenant
    try:
        refs = pg_service.query(
            "SELECT wr.id, wr.file_path FROM workspace_references wr "
            "JOIN users u ON u.id = wr.user_id "
            "WHERE u.company_id = %s AND wr.created_at < NOW() - make_interval(days => %s)",
            (company_id, days),
        ) or []
        for r in refs:
            fp = r.get("file_path")
            if fp and os.path.isfile(fp):
                try:
                    os.remove(fp)
                except OSError:
                    pass
        if refs:
            ref_ids = [r["id"] for r in refs]
            pg_service.execute(
                "UPDATE workspace_references SET extracted_text = NULL, file_path = NULL WHERE id = ANY(%s)",
                (ref_ids,),
            )
            purged_count += len(ref_ids)
    except Exception:
        pass

    # 2. Delete expired raw chat_attachments + chunks for this tenant
    try:
        atts = pg_service.query(
            "SELECT ca.id, ca.file_path FROM chat_attachments ca "
            "JOIN users u ON u.id = ca.user_id "
            "WHERE u.company_id = %s AND ca.created_at < NOW() - make_interval(days => %s)",
            (company_id, days),
        ) or []
        if atts:
            att_ids = [a["id"] for a in atts]
            pg_service.execute("DELETE FROM chat_attachment_chunks WHERE attachment_id = ANY(%s)", (att_ids,))
            pg_service.execute("DELETE FROM chat_attachments WHERE id = ANY(%s)", (att_ids,))
            for a in atts:
                fp = a.get("file_path")
                if fp and os.path.isfile(fp):
                    try:
                        os.remove(fp)
                    except OSError:
                        pass
            purged_count += len(att_ids)
    except Exception:
        pass

    now_iso = datetime.now(timezone.utc).isoformat()
    pg_service.execute(
        "INSERT INTO tenant_policies (company_id, last_purge_at, last_purge_count, updated_by, updated_at) "
        "VALUES (%s, NOW(), %s, %s, NOW()) "
        "ON CONFLICT (company_id) DO UPDATE SET "
        "  last_purge_at = NOW(), last_purge_count = EXCLUDED.last_purge_count, "
        "  updated_by = EXCLUDED.updated_by, updated_at = NOW()",
        (company_id, purged_count, actor_id),
    )
    return {"purged_count": purged_count, "cutoff_days": days, "ran_at": now_iso}
