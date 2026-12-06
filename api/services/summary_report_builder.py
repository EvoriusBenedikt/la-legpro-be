"""3-Pass Contract Summary Report Assembly Service.

Pass A (Deterministic Reuse): Maps existing clause compliance results & missing clauses -> Sections 4 & 5.
Pass B (Boundary Extraction): Extracts first 3 + last 2 pages (VLM fallback for scanned pages) -> Sections 1 & 2.
Pass C (Executive Synthesis): Structured JSON synthesis over Pass A + Pass B -> Sections 3, 6 & 7.
"""
from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from typing import Any, Literal, Optional

import fitz  # PyMuPDF

from models.summary_report import (
    ActiveReferenceItem,
    ClauseMatrixRow,
    DeadlineMilestone,
    DocumentOverview,
    MissingClauseItem,
    NextSteps,
    PartySummary,
    RiskGroupItem,
    RiskSummary,
    SummaryReportPayload,
)
from services import pg_service
from services.llm_client import VLM_PAGE_PROMPT, call_fast_llm as call_llm, call_llm_vision, extract_json

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ENGINE_VERSION = "Legal Analyzer v2.4"
NOT_SPECIFIED = "Not specified in draft"


def compute_analysis_version(doc_row: dict[str, Any]) -> str:
    """Deterministic hash of the current compliance analysis & expiration metadata."""
    raw_results = doc_row.get("results_json") or ""
    if not isinstance(raw_results, str):
        raw_results = json.dumps(raw_results, sort_keys=True, ensure_ascii=False)
    exp = str(doc_row.get("expiration_date") or "")
    digest = hashlib.sha256(f"{raw_results}|{exp}".encode("utf-8")).hexdigest()
    return digest[:16]


def _normalize_not_specified(val: Any) -> str:
    txt = str(val or "").strip()
    if not txt or txt.lower() in {"-", "—", "n/a", "none", "null", "unknown", "tidak ada", "belum ditentukan"}:
        return NOT_SPECIFIED
    return txt


def _contract_file_path(doc_id: str, filename: str) -> Optional[str]:
    ext = os.path.splitext(filename or "")[1].lower()
    if not ext:
        return None
    candidate = os.path.join(BASE_DIR, "data", "contract_files", f"{doc_id}{ext}")
    return candidate if os.path.exists(candidate) else None


def _map_risk_rating(raw_status: str) -> Literal["Low", "Medium", "High"]:
    st = (raw_status or "").strip().upper()
    if st == "FATAL":
        return "High"
    if st in {"BERESIKO", "BERISIKO", "AT RISK", "MEDIUM"}:
        return "Medium"
    return "Low"


def _split_pasal_ref(raw_pasal: str, idx: int) -> tuple[str, str]:
    txt = re.sub(r"\[seg_\d+\]\s*", "", str(raw_pasal or f"Clause {idx}")).strip()
    m = re.match(
        r"^\s*((?:pasal|article|section|bab|lampiran|schedule)\s+[A-Za-z0-9.\-]+)\s*[:\-–—]\s*(.+)$",
        txt,
        re.IGNORECASE,
    )
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return txt, ""


def _collect_citations(clause: dict[str, Any]) -> list[str]:
    seen: list[str] = []
    for key in ("dasar_hukum", "pasal_terkait", "citation"):
        val = clause.get(key)
        if isinstance(val, str) and val.strip():
            for part in re.split(r"[;\n]+", val):
                p = part.strip()
                if p and p not in seen:
                    seen.append(p)
        elif isinstance(val, list):
            for item in val:
                p = str(item or "").strip()
                if p and p not in seen:
                    seen.append(p)

    for reg in clause.get("supporting_regulations") or []:
        if isinstance(reg, dict):
            label_parts = [
                str(reg.get("nomor") or reg.get("judul") or "").strip(),
                str(reg.get("pasal") or "").strip(),
            ]
            label = " — ".join(p for p in label_parts if p)
            if label and label not in seen:
                seen.append(label)
    return seen[:6]


def _pass_a_reuse(parsed_results: dict[str, Any]) -> tuple[list[ClauseMatrixRow], RiskSummary]:
    """Pass A: Map pre-computed clause compliance results & missing clauses into Sections 4 & 5."""
    raw_clauses = parsed_results.get("results") or []
    matrix: list[ClauseMatrixRow] = []
    high_risk: list[RiskGroupItem] = []
    medium_risk: list[RiskGroupItem] = []
    low_risk: list[RiskGroupItem] = []

    for idx, c in enumerate(raw_clauses, start=1):
        if not isinstance(c, dict):
            continue
        clause_ref, title_cat = _split_pasal_ref(str(c.get("pasal") or f"Clause {idx}"), idx)
        if not title_cat:
            title_cat = str(c.get("judul") or c.get("kategori") or "").strip()
        risk_rating = _map_risk_rating(str(c.get("status") or ""))
        summary_txt = str(c.get("analisis") or c.get("ringkasan") or c.get("alasan") or "").strip()
        rec_txt = str(c.get("rekomendasi") or c.get("saran_revisi") or "").strip()
        citations = _collect_citations(c)
        page_ref = str(c.get("page") or c.get("halaman") or "—").strip() or "—"

        matrix.append(
            ClauseMatrixRow(
                clause_ref=clause_ref,
                page_ref=page_ref,
                title_category=title_cat,
                summary=summary_txt,
                risk_rating=risk_rating,
                citations=citations,
                recommendation=rec_txt,
            )
        )

        item = RiskGroupItem(
            clause_ref=clause_ref,
            title=title_cat,
            risk_rating=risk_rating,
            summary=summary_txt,
            citations=citations,
            recommendation=rec_txt,
        )
        if risk_rating == "High":
            high_risk.append(item)
        elif risk_rating == "Medium":
            medium_risk.append(item)
        else:
            low_risk.append(item)

    missing_items: list[MissingClauseItem] = []
    for mc in parsed_results.get("missing_clauses") or []:
        if isinstance(mc, dict):
            if mc.get("dismissed"):
                continue
            missing_items.append(
                MissingClauseItem(
                    clause_name=str(
                        mc.get("clause_title_id")
                        or mc.get("clause_title")
                        or mc.get("clause_name")
                        or mc.get("name")
                        or mc.get("klausul")
                        or "Mandatory Clause"
                    ).strip(),
                    importance=str(mc.get("severity") or mc.get("importance") or "Medium").strip(),
                    reason=str(
                        mc.get("risk_explanation_id")
                        or mc.get("risk_explanation")
                        or mc.get("reason")
                        or mc.get("alasan")
                        or ""
                    ).strip(),
                    suggested_text=str(
                        mc.get("recommendation_id")
                        or mc.get("recommendation")
                        or mc.get("suggested_text")
                        or mc.get("rekomendasi")
                        or ""
                    ).strip(),
                )
            )
        elif isinstance(mc, str) and mc.strip():
            missing_items.append(MissingClauseItem(clause_name=mc.strip()))

    return matrix, RiskSummary(
        high_risk=high_risk,
        medium_risk=medium_risk,
        low_risk=low_risk,
        missing_mandatory_clauses=missing_items,
    )


def _fetch_active_references(report_id: str, user_id: str) -> list[ActiveReferenceItem]:
    """Fetch active workspace references (regulations, internal SOPs, and URLs) with fetched_at."""
    refs: list[ActiveReferenceItem] = []
    excluded = {
        r["source_ref"]
        for r in pg_service.query(
            "SELECT source_ref FROM rag_source_exclusions WHERE user_id = %s",
            (str(user_id),),
        )
    }

    try:
        ws_rows = pg_service.query(
            "SELECT source_type, regulation_id, upload_id, title, portal_label, "
            "legal_status_snapshot, to_char(fetched_at, 'YYYY-MM-DD HH24:MI') AS fetched_at, status "
            "FROM workspace_references WHERE report_id = %s AND user_id = %s "
            "AND COALESCE(status, 'ready') = 'ready' ORDER BY created_at DESC LIMIT 25",
            (report_id, str(user_id)),
        )
        for w in ws_rows or []:
            src_type = w.get("source_type") or "internal"
            ref_key = (
                f"reg:{w['regulation_id']}"
                if w.get("regulation_id")
                else f"internal:{w['upload_id']}" if w.get("upload_id") else ""
            )
            if ref_key and ref_key in excluded:
                continue
            refs.append(
                ActiveReferenceItem(
                    title=str(w.get("title") or "Workspace Reference").strip(),
                    source_type=src_type,
                    legal_status=w.get("legal_status_snapshot"),
                    fetched_at=w.get("fetched_at"),
                    portal_label=w.get("portal_label"),
                )
            )
    except Exception:
        pass

    try:
        reg_rows = pg_service.query(
            "SELECT id, judul, nomor, jenis, status FROM regulations "
            "WHERE COALESCE(klasifikasi, 'Publik') = 'Publik' "
            "ORDER BY id DESC LIMIT 12"
        )
        for r in reg_rows or []:
            if f"reg:{r['id']}" in excluded:
                continue
            title = str(r.get("nomor") or r.get("judul") or f"Regulation {r['id']}").strip()
            if r.get("judul") and r.get("nomor"):
                title = f"{r['nomor']} — {r['judul']}"
            refs.append(
                ActiveReferenceItem(
                    title=title[:140],
                    source_type="regulation",
                    legal_status=r.get("status"),
                    portal_label=r.get("jenis"),
                )
            )
    except Exception:
        pass

    return refs[:16]


def _extract_boundary_text(doc_id: str, filename: str) -> str:
    """Extract first 3 pages and last 2 pages of the stored contract (VLM fallback for scanned PDF pages)."""
    # Fast path: reuse already-extracted chunks from PostgreSQL if available
    try:
        cached_rows = pg_service.query(
            "SELECT content FROM chunks WHERE source_id = %s ORDER BY chunk_index ASC",
            (doc_id,),
        ) or []
        if cached_rows:
            head_chunks = [r["content"].strip() for r in cached_rows[:3] if r.get("content")]
            tail_chunks = [r["content"].strip() for r in cached_rows[-2:] if r.get("content")] if len(cached_rows) > 3 else []
            combined = "\n\n".join(head_chunks + tail_chunks)
            if len(combined) >= 200:
                return combined[:16000]
    except Exception:
        pass

    path = _contract_file_path(doc_id, filename)
    if not path:
        return ""

    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        chunks: list[str] = []
        try:
            with fitz.open(path) as pdf:
                total = len(pdf)
                if total == 0:
                    return ""
                target_indices = sorted(set(list(range(min(3, total))) + list(range(max(0, total - 2), total))))
                for idx in target_indices:
                    page = pdf[idx]
                    txt = (page.get_text("text") or "").strip()
                    if len(txt) < 100 and page.get_images(full=False):
                        try:
                            pix = page.get_pixmap(matrix=fitz.Matrix(1.5, 1.5))
                            b64 = base64.b64encode(pix.tobytes("png")).decode("ascii")
                            vlm_txt = call_llm_vision(b64, VLM_PAGE_PROMPT, mime_type="image/png", timeout=60)
                            if vlm_txt.strip():
                                txt = vlm_txt.strip()
                        except Exception as e:
                            print(f"[SummaryBuilder] VLM fallback skipped on page {idx + 1}: {e}")
                    if txt:
                        chunks.append(f"--- PAGE {idx + 1} of {total} ---\n{txt[:4000]}")
        except Exception as e:
            print(f"[SummaryBuilder] PDF boundary read error: {e}")
        return "\n\n".join(chunks)

    if ext in {".docx", ".doc"}:
        try:
            import docx  # python-docx
            document = docx.Document(path)
            paras = [p.text.strip() for p in document.paragraphs if p.text and p.text.strip()]
            head = paras[:45]
            tail = paras[-30:] if len(paras) > 45 else []
            table_rows: list[str] = []
            for tbl in document.tables[-3:]:
                for row in tbl.rows[:12]:
                    cells = [c.text.strip().replace("\n", " ") for c in row.cells if c.text.strip()]
                    if cells:
                        table_rows.append(" | ".join(cells))
            parts = ["--- OPENING SECTIONS ---\n" + "\n".join(head)]
            if tail:
                parts.append("--- CLOSING / SIGNATURE SECTIONS ---\n" + "\n".join(tail))
            if table_rows:
                parts.append("--- CLOSING TABLES ---\n" + "\n".join(table_rows))
            return "\n\n".join(parts)[:16000]
        except Exception as e:
            print(f"[SummaryBuilder] DOCX boundary read error: {e}")
            return ""

    return ""


def _pass_b_boundary(
    doc_row: dict[str, Any],
    parsed_results: dict[str, Any],
    report_id: str,
    user_id: str,
    language: Literal["id", "en"],
) -> tuple[DocumentOverview, list[PartySummary]]:
    """Pass B: Extract Section 1 (Metadata + Active Refs) & Section 2 (Parties/Signatories)."""
    summary = parsed_results.get("summary") or {}
    filename = str(doc_row.get("filename") or "Contract")
    boundary_text = _extract_boundary_text(str(doc_row["id"]), filename)

    lang_instr = "Bahasa Indonesia" if language == "id" else "English"
    prompt = f"""You are a senior legal contract analyst. Extract exact metadata and party/signatory details from the contract boundary pages and analysis context below.

CRITICAL RULES:
1. Output ONLY valid JSON matching the schema below.
2. NEVER invent dates, signatory names, titles, or governing law. For any blank, missing, or placeholder field (e.g. "........", "[Name]"), output the exact string "{NOT_SPECIFIED}".
3. Write role, primary_rights, and core_obligations in {lang_instr}.

KNOWN ANALYSIS CONTEXT:
- Filename: {filename}
- Document Type (preliminary): {summary.get("jenis_dokumen") or NOT_SPECIFIED}
- Party 1 (preliminary): {summary.get("pihak_pertama") or NOT_SPECIFIED}
- Party 2 (preliminary): {summary.get("pihak_kedua") or NOT_SPECIFIED}
- Expiration Date (stored): {doc_row.get("expiration_date") or NOT_SPECIFIED}
- Subject: {summary.get("pokok_perjanjian") or NOT_SPECIFIED}

CONTRACT BOUNDARY TEXT (First 3 + Last 2 pages):
{boundary_text[:12000] if boundary_text else "(Source file unavailable; rely on Known Analysis Context and mark unknown fields as 'Not specified in draft'.)"}

REQUIRED JSON SCHEMA:
{{
  "overview": {{
    "document_title": "string",
    "document_type": "string",
    "execution_date": "string (or 'Not specified in draft')",
    "expiration_renewal_date": "string (or 'Not specified in draft')",
    "governing_law_jurisdiction": "string (or 'Not specified in draft')"
  }},
  "parties": [
    {{
      "party_name": "string",
      "role": "string (e.g. Vendor / Service Provider / Client)",
      "primary_rights": ["string"],
      "core_obligations": ["string"],
      "signatory_name": "string (or 'Not specified in draft')",
      "signatory_title": "string (or 'Not specified in draft')",
      "signature_status": "signed | blank_in_draft | not_specified"
    }}
  ]
}}"""

    extracted: dict[str, Any] = {}
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.0, timeout=90, max_tokens=2200)
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            extracted = parsed
    except Exception as e:
        print(f"[SummaryBuilder] Pass B LLM fallback used: {e}")

    ov_raw = extracted.get("overview") if isinstance(extracted.get("overview"), dict) else {}
    overview = DocumentOverview(
        document_title=str(ov_raw.get("document_title") or os.path.splitext(filename)[0]).strip(),
        document_type=_normalize_not_specified(ov_raw.get("document_type") or summary.get("jenis_dokumen")),
        execution_date=_normalize_not_specified(ov_raw.get("execution_date")),
        expiration_renewal_date=_normalize_not_specified(ov_raw.get("expiration_renewal_date") or doc_row.get("expiration_date")),
        governing_law_jurisdiction=_normalize_not_specified(ov_raw.get("governing_law_jurisdiction")),
        engine_version=ENGINE_VERSION,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        active_references=_fetch_active_references(report_id, user_id),
    )

    parties: list[PartySummary] = []
    for p in extracted.get("parties") or []:
        if not isinstance(p, dict):
            continue
        sig_status = str(p.get("signature_status") or "not_specified").strip()
        if sig_status not in {"signed", "blank_in_draft", "not_specified"}:
            sig_status = "not_specified"
        parties.append(
            PartySummary(
                party_name=_normalize_not_specified(p.get("party_name")),
                role=str(p.get("role") or "Party").strip(),
                primary_rights=[str(x).strip() for x in (p.get("primary_rights") or []) if str(x).strip()][:5],
                core_obligations=[str(x).strip() for x in (p.get("core_obligations") or []) if str(x).strip()][:5],
                signatory_name=_normalize_not_specified(p.get("signatory_name")),
                signatory_title=_normalize_not_specified(p.get("signatory_title")),
                signature_status=sig_status,  # type: ignore[arg-type]
            )
        )

    if not parties:
        for fallback_name, role_lbl in (
            (summary.get("pihak_pertama"), "First Party" if language == "en" else "Pihak Pertama"),
            (summary.get("pihak_kedua"), "Second Party" if language == "en" else "Pihak Kedua"),
        ):
            if fallback_name and str(fallback_name).strip():
                parties.append(PartySummary(party_name=str(fallback_name).strip(), role=role_lbl))

    return overview, parties


def _pass_c_synthesis(
    overview: DocumentOverview,
    parties: list[PartySummary],
    matrix: list[ClauseMatrixRow],
    risk_summary: RiskSummary,
    parsed_results: dict[str, Any],
    language: Literal["id", "en"],
) -> tuple[str, list[DeadlineMilestone], NextSteps]:
    """Pass C: Structured JSON synthesis for Section 3 (Exec Summary), Section 6 (Deadlines), Section 7 (Next Steps)."""
    lang_instr = "Bahasa Indonesia" if language == "id" else "English"
    summary = parsed_results.get("summary") or {}

    top_risks = (risk_summary.high_risk + risk_summary.medium_risk)[:12]
    clause_snippets = [
        {
            "clause_ref": c.clause_ref,
            "risk_rating": c.risk_rating,
            "summary": c.summary[:240],
            "recommendation": c.recommendation[:200],
        }
        for c in matrix[:25]
    ]

    prompt = f"""You are a General Counsel preparing an executive contract review brief in {lang_instr}.
Synthesize the structured findings below into:
1. executive_summary: ONE concise paragraph (3-5 sentences) covering commercial scope, overall compliance posture, and key risk drivers.
2. deadlines_milestones: Concrete dates, notice periods, payment terms, SLA windows, or renewal triggers explicitly found in the contract analysis. Never invent dates; if a trigger is event-based (e.g. "30 days prior to expiry"), state that trigger clearly.
3. next_steps:
   - immediate_revisions: Actionable Legal redlines needed before signing.
   - internal_verification: Cross-functional checks for Finance, InfoSec/IT, or Operations.
   - signoff_checklist: Final pre-execution verification items.

OVERVIEW: {overview.model_dump_json()}
PARTIES: {json.dumps([p.model_dump() for p in parties], ensure_ascii=False)}
MISSING CLAUSES: {json.dumps([m.model_dump() for m in risk_summary.missing_mandatory_clauses], ensure_ascii=False)}
TOP RISKS ({len(risk_summary.high_risk)} High, {len(risk_summary.medium_risk)} Medium, {len(risk_summary.low_risk)} Low):
{json.dumps([r.model_dump() for r in top_risks], ensure_ascii=False)}
CLAUSE SNIPPETS:
{json.dumps(clause_snippets, ensure_ascii=False)}
SUBJECT: {summary.get("pokok_perjanjian") or ""}

Output ONLY valid JSON:
{{
  "executive_summary": "string",
  "deadlines_milestones": [
    {{
      "date_or_trigger": "string",
      "event_deadline": "string",
      "responsible_party": "string",
      "required_action": "string",
      "source_ref": "string (e.g. Pasal 5)"
    }}
  ],
  "next_steps": {{
    "immediate_revisions": ["string"],
    "internal_verification": ["string"],
    "signoff_checklist": ["string"]
  }}
}}"""

    synth: dict[str, Any] = {}
    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.1, timeout=90, max_tokens=2400)
        parsed = extract_json(raw)
        if isinstance(parsed, dict):
            synth = parsed
    except Exception as e:
        print(f"[SummaryBuilder] Pass C LLM fallback used: {e}")

    exec_summary = str(synth.get("executive_summary") or "").strip()
    if not exec_summary:
        exec_summary = (
            f"{overview.document_title} ({overview.document_type}) — "
            f"{len(risk_summary.high_risk)} High risk, {len(risk_summary.medium_risk)} Medium risk, "
            f"{len(risk_summary.low_risk)} Low risk clauses reviewed."
        )

    deadlines: list[DeadlineMilestone] = []
    for d in synth.get("deadlines_milestones") or []:
        if not isinstance(d, dict):
            continue
        if not (d.get("date_or_trigger") or d.get("event_deadline")):
            continue
        deadlines.append(
            DeadlineMilestone(
                date_or_trigger=str(d.get("date_or_trigger") or NOT_SPECIFIED).strip(),
                event_deadline=str(d.get("event_deadline") or "").strip(),
                responsible_party=str(d.get("responsible_party") or NOT_SPECIFIED).strip(),
                required_action=str(d.get("required_action") or "").strip(),
                source_ref=str(d.get("source_ref") or "—").strip(),
            )
        )

    ns_raw = synth.get("next_steps") if isinstance(synth.get("next_steps"), dict) else {}
    next_steps = NextSteps(
        immediate_revisions=[str(x).strip() for x in (ns_raw.get("immediate_revisions") or []) if str(x).strip()][:8],
        internal_verification=[str(x).strip() for x in (ns_raw.get("internal_verification") or []) if str(x).strip()][:8],
        signoff_checklist=[str(x).strip() for x in (ns_raw.get("signoff_checklist") or []) if str(x).strip()][:8],
    )
    return exec_summary, deadlines, next_steps


def build_summary_report_job(
    summary_id: str,
    report_id: str,
    doc_id: str,
    user_id: str,
    language: Literal["id", "en"],
) -> None:
    """Background worker that executes Passes A -> B -> C and persists SummaryReportPayload."""
    try:
        doc_row = pg_service.query_one(
            "SELECT id, filename, company_name, results_json, "
            "to_char(expiration_date, 'YYYY-MM-DD') AS expiration_date "
            "FROM compliance_history WHERE id = %s",
            (doc_id,),
        )
        if not doc_row:
            raise ValueError(f"Document {doc_id} not found")

        raw_res = doc_row.get("results_json")
        parsed_results = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
        if not isinstance(parsed_results, dict):
            parsed_results = {}

        from services.llm_client import track_llm_usage
        from services.qa_audit_service import record_qa_audit

        with track_llm_usage() as llm_usage:
            # Pass A: Deterministic Reuse (Sections 4 & 5)
            matrix, risk_summary = _pass_a_reuse(parsed_results)

            # Pass B: Boundary Extraction (Sections 1 & 2)
            overview, parties = _pass_b_boundary(doc_row, parsed_results, report_id, user_id, language)

            # Pass C: Executive Synthesis (Sections 3, 6 & 7)
            exec_summary, deadlines, next_steps = _pass_c_synthesis(
                overview, parties, matrix, risk_summary, parsed_results, language
            )

        payload = SummaryReportPayload(
            overview=overview,
            parties=parties,
            executive_summary=exec_summary,
            clause_matrix=matrix,
            risk_summary=risk_summary,
            deadlines_milestones=deadlines,
            next_steps=next_steps,
        )

        pg_service.execute(
            "UPDATE contract_summary_reports "
            "SET status = 'ready', payload_json = %s::jsonb, error_message = NULL, updated_at = now() "
            "WHERE id = %s",
            (payload.model_dump_json(), summary_id),
        )
        u_row = pg_service.query_one("SELECT username FROM users WHERE id = %s", (user_id,))
        record_qa_audit(
            user={"id": user_id, "username": (u_row or {}).get("username", "")},
            flow_type="summary_report",
            workspace_id=report_id,
            report_id=report_id,
            doc_id=doc_id,
            question_text=f"Generate summary report ({language}): {doc_row.get('filename', doc_id)}",
            answer_text=payload.model_dump_json(),
            model_name=llm_usage.get("model_name"),
            tokens_used=llm_usage.get("tokens_used") or None,
            latency_ms=llm_usage.get("latency_ms") or None,
        )
    except Exception as e:
        pg_service.execute(
            "UPDATE contract_summary_reports "
            "SET status = 'failed', error_message = %s, updated_at = now() "
            "WHERE id = %s",
            (str(e)[:500], summary_id),
        )
