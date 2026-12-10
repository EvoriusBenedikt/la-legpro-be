"""Core SOP Studio business logic for Category 2 (Cases 8-12).

Implements:
- Case 8:  generate_sop_draft (7-section SOP + obligation-to-source traceability)
- Case 9:  revise_sop_for_regulation_change (impacted diffs + verbatim preservation)
- Case 10: build_compliance_mapping (4-status matrix + deterministic evidence guard)
- Case 11: generate_sop_from_bank_template (style/structure-aware Bank SOP draft)
- Case 12: validate_sop_draft (5-category findings + citation pre-check + non-auto-approval guard)
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Optional

from services import pg_service, rag_service
from services.llm_client import call_llm, extract_json
from services.sop_template_engine import (
    extract_docx_sections,
    markdown_to_sop_html,
)

APPROVAL_STATUS_DRAFT = "DRAFT_MEMERLUKAN_PERSETUJUAN"

MANDATORY_SOP_SECTIONS: tuple[tuple[str, str], ...] = (
    ("tujuan", "1. Tujuan"),
    ("ruang_lingkup", "2. Ruang Lingkup"),
    ("definisi", "3. Definisi"),
    ("ketentuan_umum", "4. Ketentuan Umum"),
    ("prosedur", "5. Prosedur"),
    ("tanggung_jawab", "6. Tanggung Jawab"),
    ("referensi", "7. Referensi"),
)

COMPLIANCE_STATUSES = ("Terpenuhi", "Sebagian", "Belum Diatur", "Perlu Verifikasi")

VALIDATION_CATEGORIES = (
    "TANPA_DASAR_REGULASI",
    "SALAH_KUTIP",
    "BELUM_LENGKAP",
    "BERTENTANGAN",
    "PERLU_KEPUTUSAN_INTERNAL",
)

VALIDATION_SEVERITIES = ("Tinggi", "Sedang", "Rendah")

_PASAL_CITE_RE = re.compile(r"\bPasal\s+(\d+[A-Za-z]?)\b", re.IGNORECASE)


def _normalize_tokens(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 2]


def _normalize_ws(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _load_regulation_texts(
    reg_ids: Optional[list[str]] = None,
    regulation_texts: Optional[list[dict[str, str]]] = None,
    current_user: Optional[dict] = None,
    query: str = "",
) -> list[dict[str, str]]:
    """Collect regulation source texts from explicit payloads, DB reg_ids, or RAG."""
    sources: list[dict[str, str]] = []
    for item in regulation_texts or []:
        name = str(item.get("name") or item.get("title") or "Regulasi").strip()
        text = str(item.get("text") or item.get("content") or "").strip()
        if text:
            sources.append({"name": name, "text": text})

    if reg_ids:
        for rid in reg_ids:
            try:
                reg = pg_service.query_one(
                    "SELECT id, nomor, judul FROM regulations WHERE id::text = %s",
                    (str(rid),),
                )
                chunks = pg_service.query(
                    "SELECT content FROM chunks WHERE doc_id::text = %s ORDER BY seq ASC LIMIT 40",
                    (str(rid),),
                )
                combined = "\n".join(c.get("content", "") for c in (chunks or []) if c.get("content"))
                if combined.strip():
                    label = (
                        f"{reg.get('nomor', '')} - {reg.get('judul', '')}".strip(" -")
                        if reg
                        else f"Regulasi {rid}"
                    )
                    sources.append({"name": label, "text": combined[:18000]})
            except Exception:
                pass

    if not sources and (query or "").strip():
        try:
            ctx = rag_service.retrieve_contexts(
                query,
                current_user=current_user,
                n_results=8,
            )
            for item in ctx or []:
                meta = item.get("metadata") or {}
                if meta.get("is_private") or meta.get("jenis") == "Dokumen Internal":
                    continue
                text = (item.get("text") or item.get("content") or "").strip()
                if text:
                    name = (
                        meta.get("nomor")
                        or meta.get("judul")
                        or meta.get("source")
                        or "Regulasi Referensi"
                    )
                    sources.append({"name": str(name), "text": text})
        except Exception:
            pass

    return sources


def _format_sources_for_prompt(sources: list[dict[str, str]], max_chars_each: int = 8000) -> str:
    if not sources:
        return "(Tidak ada teks regulasi eksplisit yang dilampirkan.)"
    blocks = []
    for idx, src in enumerate(sources, start=1):
        blocks.append(f"[R{idx}] {src['name']}\n{src['text'][:max_chars_each]}")
    return "\n\n---\n\n".join(blocks)


def _source_matches(ref_name: str, supplied_sources: list[dict[str, str]]) -> bool:
    if not ref_name or not supplied_sources:
        return False
    ref_norm = _normalize_ws(ref_name)
    ref_tokens = set(_normalize_tokens(ref_name))
    for idx, src in enumerate(supplied_sources, start=1):
        tag = f"r{idx}"
        sname_norm = _normalize_ws(src["name"])
        if ref_norm == tag or ref_norm in sname_norm or sname_norm in ref_norm:
            return True
        stoks = set(_normalize_tokens(src["name"]))
        if ref_tokens and stoks and len(ref_tokens & stoks) >= min(2, len(ref_tokens)):
            return True
    return False


# ── Case 8: Draft SOP dari Regulasi ───────────────────────────────────────────

DOCUMENT_LEVEL_RUBRICS: dict[str, str] = {
    "KEBIJAKAN": "Level KEBIJAKAN: fokus pada prinsip utama, batasan risk appetite, tata kelola Direksi/Dewan Komisaris, dan pengawasan strategis.",
    "BPP": "Level BPP (Buku Pedoman Perusahaan): fokus pada pedoman tingkat divisi, penerjemahan kebijakan, standar kontrol end-to-end, serta peran dan tanggung jawab.",
    "SOP": "Level SOP: fokus pada alur kerja operasional langkah demi langkah dengan kontrol Maker-Checker-Approver, input/output, SLA, dan formulir.",
    "JUKNIS": "Level JUKNIS (Petunjuk Teknis): fokus pada instruksi eksekusi teknis/sistem secara granular, penanganan kasus khusus, dan checklist layar/field.",
}


def sanitize_mermaid_flowchart(raw: Optional[str]) -> str:
    """Validate and sanitize a Mermaid flowchart definition (strip click/href/script)."""
    text = (raw or "").strip()
    if not text:
        return ""
    if not re.match(r"^(flowchart|graph)\s+", text, re.IGNORECASE):
        return ""
    safe_lines: list[str] = []
    for line in text.splitlines():
        low = line.strip().lower()
        if low.startswith("click ") or "href" in low or "<script" in low or "javascript:" in low:
            continue
        safe_lines.append(line)
    return "\n".join(safe_lines).strip()


def generate_sop_draft(
    prompt: str,
    reg_ids: Optional[list[str]] = None,
    regulation_texts: Optional[list[dict[str, str]]] = None,
    example_sop_text: Optional[str] = None,
    template_structure: Optional[dict[str, Any]] = None,
    current_user: Optional[dict] = None,
    document_level: str = "SOP",
) -> dict[str, Any]:
    """Case 8: Generate a structured 7-section SOP draft grounded in regulations with traceability."""
    sources = _load_regulation_texts(
        reg_ids=reg_ids,
        regulation_texts=regulation_texts,
        current_user=current_user,
        query=prompt,
    )
    reg_block = _format_sources_for_prompt(sources)
    example_block = (
        f"\nCONTOH GAYA SOP INTERNAL:\n{example_sop_text[:6000]}\n"
        if example_sop_text
        else ""
    )
    tpl_block = (
        f"\nSTRUKTUR TEMPLATE:\n{template_structure.get('outline_text', '')}\n"
        if template_structure and template_structure.get("outline_text")
        else ""
    )

    system_msg = (
        "Anda adalah penyusun Buku Pedoman Perusahaan (BPP) dan SOP perbankan Indonesia. "
        "Susun draft SOP yang ketat berlandaskan regulasi sumber yang diberikan.\n"
        "ATURAN:\n"
        "1. Kembalikan HANYA JSON valid tanpa narasi di luar JSON.\n"
        "2. Wajib memuat tepat 7 section keys: tujuan, ruang_lingkup, definisi, "
        "ketentuan_umum, prosedur, tanggung_jawab, referensi.\n"
        "3. Setiap kewajiban di SOP harus ditelusuri di traceability_matrix dengan "
        "regulation_source yang persis merujuk nama regulasi sumber dan pasal_ayat.\n"
        "4. Jangan mengarang persetujuan final; status selalu DRAFT_MEMERLUKAN_PERSETUJUAN.\n"
        "Skema JSON:\n"
        "{\n"
        '  "title": "SOP ...",\n'
        '  "document_number_placeholder": "[NOMOR_DOKUMEN]",\n'
        '  "sections": {\n'
        '    "tujuan": {"heading": "1. Tujuan", "content_markdown": "...", "regulation_refs": ["..."]},\n'
        '    "ruang_lingkup": {"heading": "2. Ruang Lingkup", "content_markdown": "...", "regulation_refs": []},\n'
        '    "definisi": {"heading": "3. Definisi", "content_markdown": "...", "regulation_refs": []},\n'
        '    "ketentuan_umum": {"heading": "4. Ketentuan Umum", "content_markdown": "...", "regulation_refs": []},\n'
        '    "prosedur": {"heading": "5. Prosedur", "content_markdown": "...", "regulation_refs": []},\n'
        '    "tanggung_jawab": {"heading": "6. Tanggung Jawab", "content_markdown": "...", "regulation_refs": []},\n'
        '    "referensi": {"heading": "7. Referensi", "content_markdown": "...", "regulation_refs": []}\n'
        "  },\n"
        '  "traceability_matrix": [\n'
        '    {"obligation_id": "OBL-01", "regulation_source": "...", "pasal_ayat": "Pasal ...", '
        '"obligation_summary": "...", "sop_section": "Ketentuan Umum", "sop_clause_ref": "4.1"}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"INSTRUKSI PENGGUNA:\n{prompt}\n\n"
        f"REGULASI SUMBER:\n{reg_block}"
        f"{example_block}"
        f"{tpl_block}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    if not isinstance(parsed, dict):
        parsed = {}

    title = str(parsed.get("title") or "Draft SOP").strip()
    doc_num = str(parsed.get("document_number_placeholder") or "[NOMOR_DOKUMEN]").strip()
    raw_sections = parsed.get("sections") if isinstance(parsed.get("sections"), dict) else {}

    normalized_sections: dict[str, dict[str, Any]] = {}
    missing_sections: list[str] = []
    md_parts: list[str] = [f"# {title}\n\n**Nomor Dokumen:** {doc_num}  \n**Status:** DRAFT — MEMERLUKAN PERSETUJUAN\n"]

    for key, default_heading in MANDATORY_SOP_SECTIONS:
        sec = raw_sections.get(key)
        if not isinstance(sec, dict) or not str(sec.get("content_markdown") or "").strip():
            missing_sections.append(key)
            sec_obj = {
                "heading": default_heading,
                "content_markdown": "_[PERLU DILENGKAPI — Bagian ini belum terisi oleh draf awal.]_",
                "regulation_refs": [],
            }
        else:
            sec_obj = {
                "heading": str(sec.get("heading") or default_heading).strip(),
                "content_markdown": str(sec.get("content_markdown") or "").strip(),
                "regulation_refs": [str(r) for r in (sec.get("regulation_refs") or []) if r],
            }
        normalized_sections[key] = sec_obj
        md_parts.append(f"## {sec_obj['heading']}\n\n{sec_obj['content_markdown']}\n")

    raw_matrix = parsed.get("traceability_matrix")
    matrix: list[dict[str, Any]] = []
    if isinstance(raw_matrix, list):
        for idx, row in enumerate(raw_matrix, start=1):
            if not isinstance(row, dict):
                continue
            reg_src = str(row.get("regulation_source") or "").strip()
            pasal_ayat = str(row.get("pasal_ayat") or "-").strip()
            verified = _source_matches(reg_src, sources) if sources else False
            grounding = _extract_grounding_excerpt(reg_src, pasal_ayat, sources) if sources else {}
            matrix.append(
                {
                    "obligation_id": str(row.get("obligation_id") or f"OBL-{idx:02d}"),
                    "regulation_source": reg_src,
                    "pasal_ayat": pasal_ayat,
                    "obligation_summary": str(row.get("obligation_summary") or "").strip(),
                    "sop_section": str(row.get("sop_section") or "").strip(),
                    "sop_clause_ref": str(row.get("sop_clause_ref") or "-").strip(),
                    "source_verified": verified,
                    "matched_source_name": grounding.get("matched_source_name"),
                    "matched_pasal": grounding.get("matched_pasal"),
                    "source_excerpt": grounding.get("source_excerpt"),
                }
            )

    if matrix:
        md_parts.append("## Matriks Ketelusuran Regulasi\n")
        md_parts.append("| ID | Regulasi Sumber | Pasal/Ayat | Kewajiban | Bagian SOP | Referensi Klausul |")
        md_parts.append("|---|---|---|---|---|---|")
        for r in matrix:
            md_parts.append(
                f"| {r['obligation_id']} | {r['regulation_source']} | {r['pasal_ayat']} | "
                f"{r['obligation_summary']} | {r['sop_section']} | {r['sop_clause_ref']} |"
            )

    draft_markdown = "\n".join(md_parts).strip()
    draft_html = markdown_to_sop_html(draft_markdown, draft_banner=True)
    raci_matrix = parsed.get("raci_matrix") if isinstance(parsed.get("raci_matrix"), list) else []
    sla_table = parsed.get("sla_table") if isinstance(parsed.get("sla_table"), list) else []
    process_flow_mermaid = sanitize_mermaid_flowchart(
        parsed.get("process_flow_mermaid") if isinstance(parsed.get("process_flow_mermaid"), str) else ""
    )
    regulatory_conflicts = (
        parsed.get("regulatory_conflicts")
        if isinstance(parsed.get("regulatory_conflicts"), list)
        else []
    )

    return {
        "title": title,
        "document_level": document_level if document_level in DOCUMENT_LEVEL_RUBRICS else "SOP",
        "document_number_placeholder": doc_num,
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
        "sections": normalized_sections,
        "missing_mandatory_sections": missing_sections,
        "traceability_matrix": matrix,
        "raci_matrix": raci_matrix,
        "sla_table": sla_table,
        "process_flow_mermaid": process_flow_mermaid,
        "regulatory_conflicts": regulatory_conflicts,
        "sources_used": [s["name"] for s in sources],
        "draft_markdown": draft_markdown,
        "draft_html": draft_html,
    }


# ── Case 9: Revisi SOP Akibat Perubahan Regulasi ──────────────────────────────

def apply_sop_revisions(
    sections: list[dict[str, str]],
    revisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministically apply proposed revisions to impacted sections while preserving untouched sections verbatim."""
    by_id = {s["section_id"]: s for s in sections}
    rev_by_id: dict[str, dict[str, Any]] = {}
    applied_revisions: list[dict[str, Any]] = []

    for rev in revisions or []:
        if not isinstance(rev, dict):
            continue
        sid = str(rev.get("section_id") or "").strip()
        if sid not in by_id:
            continue
        orig = by_id[sid]
        before_text = str(rev.get("before_text") or orig["raw"]).strip()
        after_text = str(rev.get("after_text") or rev.get("proposed_redaction") or orig["raw"]).strip()
        proposed_redaction = str(rev.get("proposed_redaction") or after_text).strip()
        diff_lines = list(
            difflib.unified_diff(
                orig["raw"].splitlines(),
                after_text.splitlines(),
                fromfile=f"{sid} (Sebelum)",
                tofile=f"{sid} (Sesudah)",
                lineterm="",
            )
        )
        entry = {
            "section_id": sid,
            "section_title": str(rev.get("section_title") or orig["heading"]),
            "before_text": before_text,
            "after_text": after_text,
            "change_reason": str(rev.get("change_reason") or "").strip(),
            "old_regulation_ref": str(rev.get("old_regulation_ref") or "-").strip(),
            "new_regulation_ref": str(rev.get("new_regulation_ref") or "-").strip(),
            "proposed_redaction": proposed_redaction,
            "diff_unified": "\n".join(diff_lines),
        }
        rev_by_id[sid] = entry
        applied_revisions.append(entry)

    unchanged_sections: list[dict[str, str]] = []
    full_parts: list[str] = []
    for sec in sections:
        sid = sec["section_id"]
        if sid in rev_by_id:
            full_parts.append(rev_by_id[sid]["after_text"])
        else:
            unchanged_sections.append(
                {
                    "section_id": sid,
                    "heading": sec["heading"],
                    "raw": sec["raw"],
                }
            )
            full_parts.append(sec["raw"])

    revised_full_markdown = "\n\n".join(full_parts).strip()
    return {
        "revisions": applied_revisions,
        "unchanged_sections": unchanged_sections,
        "revised_full_markdown": revised_full_markdown,
    }


def revise_sop_for_regulation_change(
    existing_sop_text: str,
    old_regulation_text: str,
    new_regulation_text: str,
    prompt: str = "",
    current_user: Optional[dict] = None,
) -> dict[str, Any]:
    """Case 9: Identify SOP sections impacted by a regulatory change and preserve untouched sections verbatim."""
    sections = extract_docx_sections(existing_sop_text, is_file=False)
    sections_prompt = "\n\n".join(
        f"[{s['section_id']}] {s['heading']}\n{s['raw']}" for s in sections
    )

    system_msg = (
        "Anda adalah analis kepatuhan SOP perbankan Indonesia. "
        "Bandingkan REGULASI LAMA vs REGULASI BARU terhadap SOP EKSISTING yang sudah dibagi menjadi section_id (S1..Sn).\n"
        "ATURAN:\n"
        "1. Kembalikan HANYA JSON valid.\n"
        "2. Hanya masukkan section_id yang BENAR-BENAR terdampak oleh perubahan regulasi ke dalam array `revisions`.\n"
        "3. Jangan mengubah atau memasukkan bagian yang tidak terdampak.\n"
        "4. Untuk setiap revisi, sertakan before_text, after_text, change_reason, old_regulation_ref, new_regulation_ref, proposed_redaction.\n"
        "Skema JSON:\n"
        "{\n"
        '  "title": "Revisi SOP ...",\n'
        '  "regulatory_changes_summary": [\n'
        '    {"old_provision": "...", "new_provision": "...", "change_type": "Diperketat|Ditambah|Dihapus|Diubah", "basis": "Pasal ..."}\n'
        "  ],\n"
        '  "revisions": [\n'
        '    {"section_id": "S2", "section_title": "...", "before_text": "...", "after_text": "...", '
        '"change_reason": "...", "old_regulation_ref": "...", "new_regulation_ref": "...", "proposed_redaction": "..."}\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"INSTRUKSI TAMBAHAN: {prompt or 'Sesuaikan SOP dengan regulasi terbaru.'}\n\n"
        f"SOP EKSISTING (TERSTRUKTUR):\n{sections_prompt[:14000]}\n\n"
        f"REGULASI LAMA:\n{old_regulation_text[:10000]}\n\n"
        f"REGULASI BARU:\n{new_regulation_text[:10000]}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    if not isinstance(parsed, dict):
        parsed = {}

    applied = apply_sop_revisions(sections, parsed.get("revisions") or [])
    draft_html = markdown_to_sop_html(applied["revised_full_markdown"], draft_banner=True)

    return {
        "title": str(parsed.get("title") or "Usulan Revisi SOP").strip(),
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
        "regulatory_changes_summary": parsed.get("regulatory_changes_summary") or [],
        "revisions": applied["revisions"],
        "unchanged_sections": applied["unchanged_sections"],
        "total_sections": len(sections),
        "impacted_count": len(applied["revisions"]),
        "unchanged_count": len(applied["unchanged_sections"]),
        "revised_full_markdown": applied["revised_full_markdown"],
        "draft_html": draft_html,
    }


# ── Case 10: Regulatory Compliance Mapping ────────────────────────────────────

def _verify_evidence_in_sops(
    bukti: str,
    dokumen_internal: str,
    internal_sops: list[dict[str, str]],
) -> bool:
    """Deterministic anti-assumption guard: verify quoted evidence exists in cited SOP."""
    quote = (bukti or "").strip()
    if not quote or quote in ("-", "N/A", "Tidak ada", "Belum ada"):
        return False

    # Candidate SOP texts: prefer matching dokumen_internal, fall back to all if only 1 SOP
    candidates = [
        s["text"]
        for s in internal_sops
        if dokumen_internal and (
            _normalize_ws(dokumen_internal) in _normalize_ws(s["name"])
            or _normalize_ws(s["name"]) in _normalize_ws(dokumen_internal)
        )
    ]
    if not candidates:
        candidates = [s["text"] for s in internal_sops]

    quote_norm = _normalize_ws(quote)
    quote_tokens = _normalize_tokens(quote)

    for sop_text in candidates:
        sop_norm = _normalize_ws(sop_text)
        if quote_norm and quote_norm in sop_norm:
            return True
        if quote_tokens:
            sop_token_set = set(_normalize_tokens(sop_text))
            overlap = sum(1 for t in quote_tokens if t in sop_token_set)
            if (overlap / len(quote_tokens)) >= 0.5:
                return True
    return False


def build_compliance_mapping(
    regulation_text: str = "",
    reg_ids: Optional[list[str]] = None,
    internal_sops: Optional[list[dict[str, str]]] = None,
    prompt: str = "",
    current_user: Optional[dict] = None,
) -> dict[str, Any]:
    """Case 10: Build a regulation-to-multi-SOP compliance matrix with deterministic evidence verification."""
    reg_sources = _load_regulation_texts(
        reg_ids=reg_ids,
        regulation_texts=[{"name": "Regulasi Target", "text": regulation_text}] if regulation_text else None,
        current_user=current_user,
        query=prompt,
    )
    sops = [
        {"name": str(s.get("name") or f"SOP-{i}"), "text": str(s.get("text") or "")}
        for i, s in enumerate(internal_sops or [], start=1)
        if str(s.get("text") or "").strip()
    ]

    reg_block = _format_sources_for_prompt(reg_sources)
    sop_block = "\n\n---\n\n".join(
        f"[SOP: {s['name']}]\n{s['text'][:10000]}" for s in sops
    ) or "(Tidak ada SOP internal yang dilampirkan.)"

    system_msg = (
        "Anda adalah auditor kepatuhan regulasi perbankan Indonesia. "
        "Petakan setiap kewajiban dalam REGULASI terhadap daftar SOP INTERNAL.\n"
        "ATURAN KETAT:\n"
        "1. Kembalikan HANYA JSON valid.\n"
        "2. `status` HARUS tepat salah satu dari: Terpenuhi, Sebagian, Belum Diatur, Perlu Verifikasi.\n"
        "3. DILARANG berasumsi! Jika `status` adalah Terpenuhi atau Sebagian, `bukti_pendukung` WAJIB berisi "
        "kutipan teks langsung (verbatim) dari SOP INTERNAL yang dirujuk. Jika tidak ada kutipan pasti, gunakan status `Perlu Verifikasi` atau `Belum Diatur`.\n"
        "Skema JSON:\n"
        "{\n"
        '  "title": "Matriks Pemetaan Kepatuhan ...",\n'
        '  "rows": [\n'
        '    {\n'
        '      "pasal_ketentuan": "Pasal ...",\n'
        '      "kewajiban": "...",\n'
        '      "dokumen_internal": "Nama SOP",\n'
        '      "bagian_sop": "Bagian / Bab ...",\n'
        '      "status": "Terpenuhi|Sebagian|Belum Diatur|Perlu Verifikasi",\n'
        '      "bukti_pendukung": "kutipan persis dari SOP",\n'
        '      "gap": "...",\n'
        '      "rekomendasi": "..."\n'
        '    }\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"KONTEKS/FOKUS: {prompt or 'Petakan seluruh kewajiban utama.'}\n\n"
        f"REGULASI:\n{reg_block}\n\n"
        f"DOKUMEN SOP INTERNAL:\n{sop_block}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    if not isinstance(parsed, dict):
        parsed = {}

    summary = {s: 0 for s in COMPLIANCE_STATUSES}
    rows_out: list[dict[str, Any]] = []
    for raw_row in parsed.get("rows") or []:
        if not isinstance(raw_row, dict):
            continue
        status = str(raw_row.get("status") or "Perlu Verifikasi").strip()
        if status not in COMPLIANCE_STATUSES:
            status = "Perlu Verifikasi"
        dok = str(raw_row.get("dokumen_internal") or "-").strip()
        bukti = str(raw_row.get("bukti_pendukung") or "").strip()
        gap = str(raw_row.get("gap") or "-").strip()

        evidence_verified = False
        if status in ("Terpenuhi", "Sebagian"):
            if _verify_evidence_in_sops(bukti, dok, sops):
                evidence_verified = True
            else:
                status = "Perlu Verifikasi"
                evidence_verified = False
                note = "[Verifikasi otomatis: kutipan bukti pendukung tidak ditemukan pada dokumen internal yang dirujuk.]"
                gap = f"{gap} {note}".strip() if gap and gap != "-" else note

        summary[status] += 1
        rows_out.append(
            {
                "pasal_ketentuan": str(raw_row.get("pasal_ketentuan") or "-").strip(),
                "kewajiban": str(raw_row.get("kewajiban") or "").strip(),
                "dokumen_internal": dok,
                "bagian_sop": str(raw_row.get("bagian_sop") or "-").strip(),
                "status": status,
                "bukti_pendukung": bukti or "-",
                "gap": gap,
                "rekomendasi": str(raw_row.get("rekomendasi") or "-").strip(),
                "evidence_verified": evidence_verified,
            }
        )

    md_lines = [
        "| Pasal/Ketentuan | Kewajiban | Dokumen Internal | Bagian SOP | Status | Bukti Pendukung | Gap | Rekomendasi |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows_out:
        md_lines.append(
            f"| {r['pasal_ketentuan']} | {r['kewajiban']} | {r['dokumen_internal']} | "
            f"{r['bagian_sop']} | {r['status']} | {r['bukti_pendukung']} | {r['gap']} | {r['rekomendasi']} |"
        )

    return {
        "title": str(parsed.get("title") or "Matriks Pemetaan Kepatuhan Regulasi vs SOP Internal").strip(),
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
        "summary": summary,
        "rows": rows_out,
        "matrix_markdown": "\n".join(md_lines),
    }


# ── Case 11: Dokumen Mengikuti Template Bank (DOCX) ───────────────────────────

def generate_sop_from_bank_template(
    template_structure: dict[str, Any],
    approved_example_text: Optional[str] = None,
    regulation_texts: Optional[list[dict[str, str]]] = None,
    reg_ids: Optional[list[str]] = None,
    prompt: str = "",
    title: Optional[str] = None,
    current_user: Optional[dict] = None,
) -> dict[str, Any]:
    """Case 11: Generate an SOP draft strictly conforming to a Bank DOCX template skeleton & style."""
    sources = _load_regulation_texts(
        reg_ids=reg_ids,
        regulation_texts=regulation_texts,
        current_user=current_user,
        query=prompt,
    )
    reg_block = _format_sources_for_prompt(sources)
    outline = template_structure.get("outline_text") or "(Template standar)"
    placeholders = template_structure.get("placeholders") or []
    tables = template_structure.get("tables") or []

    system_msg = (
        "Anda adalah penyusun dokumen kebijakan & SOP resmi Bank di Indonesia. "
        "Susun draft SOP yang MENGIKUTI PERSIS struktur Bab/Subbab, penomoran, skema tabel, "
        "dan gaya bahasa formal dari template Bank yang diberikan.\n"
        "ATURAN:\n"
        "1. Kembalikan HANYA JSON valid.\n"
        "2. Pertahankan penomoran dan nama Bab/Subbab dari template.\n"
        "3. Isi nilai untuk placeholder template di `metadata_values`.\n"
        "4. Status dokumen selalu DRAFT_MEMERLUKAN_PERSETUJUAN.\n"
        "Skema JSON:\n"
        "{\n"
        '  "title": "SOP ...",\n'
        '  "document_number": "[NOMOR_DOKUMEN]",\n'
        '  "metadata_values": {"UNIT_KERJA": "...", "TANGGAL_BERLAKU": "[TANGGAL_BERLAKU]"},\n'
        '  "sections_markdown": "## BAB I ...\\n...",\n'
        '  "tables_included": true\n'
        "}"
    )
    user_msg = (
        f"INSTRUKSI PENGGUNA: {prompt}\n"
        f"JUDUL TARGET: {title or '(sesuaikan dengan instruksi)'}\n\n"
        f"STRUKTUR TEMPLATE BANK:\n{outline}\n"
        f"PLACEHOLDER TERDETEKSI: {json.dumps(placeholders, ensure_ascii=False)}\n"
        f"TABEL TERDETEKSI: {json.dumps(tables, ensure_ascii=False)}\n\n"
        + (f"CONTOH SOP YANG SUDAH DISETUJUI:\n{approved_example_text[:6000]}\n\n" if approved_example_text else "")
        + f"REGULASI SUMBER:\n{reg_block}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    if not isinstance(parsed, dict):
        parsed = {}

    resolved_title = str(parsed.get("title") or title or "Draft SOP Template Bank").strip()
    doc_num = str(parsed.get("document_number") or "[NOMOR_DOKUMEN]").strip()
    sections_md = str(parsed.get("sections_markdown") or "").strip()
    metadata_values = parsed.get("metadata_values") if isinstance(parsed.get("metadata_values"), dict) else {}
    metadata_values.setdefault("document_number", doc_num)

    headings = template_structure.get("headings") or []
    numbering_preserved = True
    if headings and sections_md:
        # Check that at least one template heading keyword/pattern appears in output
        patterns = [h.get("text", "").split()[0].lower() for h in headings if h.get("text")]
        numbering_preserved = any(p in sections_md.lower() for p in patterns) if patterns else True

    draft_html = markdown_to_sop_html(sections_md, draft_banner=True)

    return {
        "title": resolved_title,
        "document_number": doc_num,
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
        "metadata_values": metadata_values,
        "draft_markdown": sections_md,
        "draft_html": draft_html,
        "template_compliance": {
            "numbering_preserved": numbering_preserved,
            "tables_included": bool(parsed.get("tables_included", bool(tables))),
            "placeholders_filled": bool(metadata_values),
            "draft_watermark_applied": True,
        },
    }


# ── Case 12: Validasi Draft Sebelum Finalisasi ────────────────────────────────

def _find_unmatched_pasal_citations(
    draft_text: str,
    source_regulations: list[dict[str, str]],
) -> list[str]:
    """Deterministically detect Pasal X citations in draft_text that do not appear in source_regulations."""
    if not source_regulations:
        return []
    combined_reg = "\n".join(s.get("text", "") for s in source_regulations)
    reg_pasals = {m.lower() for m in _PASAL_CITE_RE.findall(combined_reg)}
    draft_pasals = _PASAL_CITE_RE.findall(draft_text or "")

    unmatched: list[str] = []
    for num in draft_pasals:
        if num.lower() not in reg_pasals:
            label = f"Pasal {num}"
            if label not in unmatched:
                unmatched.append(label)
    return unmatched


def validate_sop_draft(
    draft_text: str,
    source_regulations: Optional[list[dict[str, str]]] = None,
    reference_sops: Optional[list[dict[str, str]]] = None,
    prompt: str = "",
    current_user: Optional[dict] = None,
) -> dict[str, Any]:
    """Case 12: Audit an AI-generated SOP draft against source regulations & reference SOPs.

    NEVER auto-approves the draft.
    """
    regs = [
        {"name": str(r.get("name") or f"Regulasi-{i}"), "text": str(r.get("text") or "")}
        for i, r in enumerate(source_regulations or [], start=1)
        if str(r.get("text") or "").strip()
    ]
    refs = [
        {"name": str(s.get("name") or f"SOP-Ref-{i}"), "text": str(s.get("text") or "")}
        for i, s in enumerate(reference_sops or [], start=1)
        if str(s.get("text") or "").strip()
    ]

    unmatched_pasals = _find_unmatched_pasal_citations(draft_text, regs)
    reg_block = _format_sources_for_prompt(regs)
    ref_block = "\n\n---\n\n".join(
        f"[SOP Referensi: {s['name']}]\n{s['text'][:6000]}" for s in refs
    ) or "(Tidak ada SOP referensi tambahan.)"

    precheck_hint = (
        f"TEMUAN PRA-CEK SITASI OTOMATIS (Pasal berikut dikutip di draft namun tidak ditemukan di regulasi sumber): "
        f"{', '.join(unmatched_pasals)}\n"
        if unmatched_pasals
        else ""
    )

    system_msg = (
        "Anda adalah Quality Assurance & Reviewer Kepatuhan SOP perbankan Indonesia. "
        "Audit DRAF SOP AI berikut terhadap REGULASI SUMBER dan SOP REFERENSI.\n"
        "ATURAN:\n"
        "1. Kembalikan HANYA JSON valid.\n"
        "2. Setiap temuan wajib memakai `category` dari tepat 5 nilai ini: "
        "TANPA_DASAR_REGULASI, SALAH_KUTIP, BELUM_LENGKAP, BERTENTANGAN, PERLU_KEPUTUSAN_INTERNAL.\n"
        "3. `severity` wajib salah satu dari: Tinggi, Sedang, Rendah.\n"
        "4. Jangan pernah mengesahkan dokumen. Status selalu DRAFT_MEMERLUKAN_PERSETUJUAN.\n"
        "Skema JSON:\n"
        "{\n"
        '  "title": "Hasil Validasi Draft SOP",\n'
        '  "findings": [\n'
        '    {\n'
        '      "finding_id": "F-01",\n'
        '      "category": "TANPA_DASAR_REGULASI|SALAH_KUTIP|BELUM_LENGKAP|BERTENTANGAN|PERLU_KEPUTUSAN_INTERNAL",\n'
        '      "severity": "Tinggi|Sedang|Rendah",\n'
        '      "draft_section": "...",\n'
        '      "draft_excerpt": "...",\n'
        '      "source_reference": "...",\n'
        '      "issue_description": "...",\n'
        '      "suggested_correction": "..."\n'
        '    }\n'
        "  ]\n"
        "}"
    )
    user_msg = (
        f"CATATAN REVIEWER: {prompt or 'Lakukan validasi menyeluruh sebelum finalisasi.'}\n"
        f"{precheck_hint}\n"
        f"DRAF SOP YANG DIVALIDASI:\n{(draft_text or '')[:14000]}\n\n"
        f"REGULASI SUMBER:\n{reg_block}\n\n"
        f"SOP REFERENSI:\n{ref_block}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    if not isinstance(parsed, dict):
        parsed = {}

    findings: list[dict[str, Any]] = []
    for idx, f in enumerate(parsed.get("findings") or [], start=1):
        if not isinstance(f, dict):
            continue
        cat = str(f.get("category") or "TANPA_DASAR_REGULASI").strip().upper()
        if cat not in VALIDATION_CATEGORIES:
            cat = "PERLU_KEPUTUSAN_INTERNAL"
        sev = str(f.get("severity") or "Sedang").strip().capitalize()
        if sev not in VALIDATION_SEVERITIES:
            sev = "Sedang"
        findings.append(
            {
                "finding_id": str(f.get("finding_id") or f"F-{idx:02d}"),
                "category": cat,
                "severity": sev,
                "draft_section": str(f.get("draft_section") or "-").strip(),
                "draft_excerpt": str(f.get("draft_excerpt") or "-").strip(),
                "source_reference": str(f.get("source_reference") or "-").strip(),
                "issue_description": str(f.get("issue_description") or "").strip(),
                "suggested_correction": str(f.get("suggested_correction") or "").strip(),
            }
        )

    # Ensure every deterministic unmatched Pasal citation is represented in findings
    existing_text = " ".join(
        f"{x['draft_excerpt']} {x['source_reference']} {x['issue_description']}" for x in findings
    ).lower()
    for cite in unmatched_pasals:
        if cite.lower() not in existing_text:
            findings.append(
                {
                    "finding_id": f"F-{len(findings) + 1:02d}",
                    "category": "SALAH_KUTIP",
                    "severity": "Tinggi",
                    "draft_section": "Sitasi Regulasi",
                    "draft_excerpt": cite,
                    "source_reference": "Regulasi Sumber",
                    "issue_description": f"Pra-cek otomatis: {cite} dikutip dalam draf tetapi tidak ditemukan pada teks regulasi sumber.",
                    "suggested_correction": f"Verifikasi nomor {cite} terhadap naskah asli regulasi sumber.",
                }
            )

    by_category = {c: 0 for c in VALIDATION_CATEGORIES}
    by_severity = {s: 0 for s in VALIDATION_SEVERITIES}
    for f in findings:
        by_category[f["category"]] += 1
        by_severity[f["severity"]] += 1

    return {
        "title": str(parsed.get("title") or "Hasil Validasi Draft SOP").strip(),
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
        "requires_human_signoff": True,
        "disclaimer": (
            "Hasil validasi ini TIDAK mengesahkan atau menyetujui dokumen secara otomatis. "
            "Dokumen tetap berstatus DRAFT — MEMERLUKAN PERSETUJUAN pejabat berwenang."
        ),
        "unmatched_citations": unmatched_pasals,
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "by_category": by_category,
            "by_severity": by_severity,
        },
    }


# ── Phase 2: Grounding Excerpts, Section Editing, Targeted Regen & Validation Patch ──

def _extract_grounding_excerpt(
    ref_name: str,
    pasal_ayat: str,
    supplied_sources: list[dict[str, str]],
    window: int = 200,
) -> dict[str, Any]:
    """Return verbatim ~400-char grounding excerpt from supplied sources if matched."""
    if not supplied_sources:
        return {"matched_source_name": None, "matched_pasal": None, "source_excerpt": None}

    matched_src: Optional[dict[str, str]] = None
    ref_norm = _normalize_ws(ref_name or "")
    ref_tokens = set(_normalize_tokens(ref_name or ""))
    for idx, src in enumerate(supplied_sources, start=1):
        sname = src.get("name") or ""
        sname_norm = _normalize_ws(sname)
        if ref_norm and (ref_norm == f"r{idx}" or ref_norm in sname_norm or sname_norm in ref_norm):
            matched_src = src
            break
        stoks = set(_normalize_tokens(sname))
        if ref_tokens and stoks and len(ref_tokens & stoks) >= min(2, len(ref_tokens)):
            matched_src = src
            break
    if not matched_src:
        matched_src = supplied_sources[0]

    body = matched_src.get("text") or ""
    if not body:
        return {
            "matched_source_name": matched_src.get("name"),
            "matched_pasal": pasal_ayat or None,
            "source_excerpt": None,
        }

    needle = (pasal_ayat or "").strip()
    pos = -1
    if needle:
        m = re.search(re.escape(needle), body, re.IGNORECASE)
        if m:
            pos = m.start()
        else:
            pm = re.search(r"Pasal\s+\d+[A-Za-z]?", needle, re.IGNORECASE)
            if pm:
                m2 = re.search(re.escape(pm.group(0)), body, re.IGNORECASE)
                if m2:
                    pos = m2.start()

    if pos >= 0:
        start = max(0, pos - window)
        end = min(len(body), pos + window)
        excerpt = body[start:end].strip()
    else:
        excerpt = body[: window * 2].strip()

    return {
        "matched_source_name": matched_src.get("name"),
        "matched_pasal": needle or None,
        "source_excerpt": excerpt,
    }


def _rebuild_markdown_from_sections(title: str, doc_num: str, sections: dict[str, Any]) -> str:
    """Deterministically assemble full SOP Markdown from structured sections dict."""
    lines = [f"# {title or 'Draft SOP'}"]
    if doc_num:
        lines.append(f"**Nomor Dokumen:** {doc_num}")
    lines.append("")
    for key, sec in (sections or {}).items():
        if not isinstance(sec, dict):
            continue
        heading = str(sec.get("heading") or key).strip()
        body = str(sec.get("content_markdown") or "").strip()
        lines.append(f"## {heading}")
        lines.append(body)
        lines.append("")
    return "\n".join(lines).strip()


def update_sop_run_section(
    result: dict[str, Any],
    section_key: str,
    content_markdown: str,
) -> dict[str, Any]:
    """Deterministically update one section of a draft run, re-render HTML, and preserve non-approval."""
    updated = dict(result or {})
    sections = dict(updated.get("sections") or {})
    if section_key not in sections:
        raise ValueError(f"Bagian '{section_key}' tidak ditemukan dalam dokumen.")

    sec_obj = dict(sections[section_key] or {})
    sec_obj["content_markdown"] = content_markdown
    sections[section_key] = sec_obj
    updated["sections"] = sections

    title = str(updated.get("title") or "Draft SOP")
    doc_num = str(updated.get("document_number_placeholder") or "")
    full_md = _rebuild_markdown_from_sections(title, doc_num, sections)
    updated["draft_markdown"] = full_md
    updated["draft_html"] = markdown_to_sop_html(full_md)
    updated["approval_status"] = APPROVAL_STATUS_DRAFT
    updated["auto_approved"] = False
    return updated


def regenerate_sop_run_section(
    result: dict[str, Any],
    section_key: str,
    instruction: str,
    preserve_citations: bool = True,
) -> tuple[dict[str, Any], str]:
    """Targeted low-temp LLM regeneration of a single section, preserving all sibling sections verbatim."""
    sections = dict((result or {}).get("sections") or {})
    if section_key not in sections:
        raise ValueError(f"Bagian '{section_key}' tidak ditemukan dalam dokumen.")

    target_sec = dict(sections[section_key] or {})
    before_text = str(target_sec.get("content_markdown") or "")
    sibling_outline = "\n".join(
        f"- {k}: {(v or {}).get('heading', k)}"
        for k, v in sections.items()
        if k != section_key and isinstance(v, dict)
    )

    system_msg = (
        "Anda adalah spesialis penyusunan SOP/BPP perbankan Indonesia. "
        "Tugas Anda HANYA memperbarui satu bagian SOP sesuai instruksi pengguna tanpa mengubah bagian lain. "
        "Kembalikan JSON ketat: {\"content_markdown\": \"...\"}."
    )
    user_msg = (
        f"JUDUL DOKUMEN: {(result or {}).get('title', 'Draft SOP')}\n"
        f"BAGIAN YANG DIPERBARUI: {target_sec.get('heading', section_key)} (key={section_key})\n"
        f"OUTLINE BAGIAN LAIN (jangan diduplikasi):\n{sibling_outline}\n\n"
        f"ISI SAAT INI:\n{before_text}\n\n"
        f"INSTRUKSI PERBAIKAN: {instruction}\n"
        f"PERTAHANKAN SITASI REGULASI: {'Ya' if preserve_citations else 'Opsional'}\n"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    new_content = ""
    if isinstance(parsed, dict) and isinstance(parsed.get("content_markdown"), str):
        new_content = parsed["content_markdown"].strip()
    elif isinstance(raw_resp, str) and raw_resp.strip() and not raw_resp.strip().startswith("{"):
        new_content = raw_resp.strip()
    if not new_content:
        raise ValueError("AI tidak menghasilkan konten baru untuk bagian ini. Silakan coba lagi.")

    updated = update_sop_run_section(result, section_key, new_content)
    diff_lines = list(
        difflib.unified_diff(
            before_text.splitlines(),
            new_content.splitlines(),
            fromfile=f"{section_key}_before",
            tofile=f"{section_key}_after",
            lineterm="",
        )
    )
    return updated, "\n".join(diff_lines)


def apply_validation_fixes_to_draft(
    draft_text: str,
    findings: list[dict[str, Any]],
    selected_indices: list[int],
    internal_decisions: Optional[dict[str, str]] = None,
    title: str = "Draft SOP (Diperbaiki)",
) -> dict[str, Any]:
    """Apply selected validation findings + internal decisions to produce a patched draft & unified diff."""
    decisions = internal_decisions or {}
    chosen: list[dict[str, Any]] = []
    for idx in selected_indices:
        if 0 <= idx < len(findings):
            item = dict(findings[idx])
            if str(idx) in decisions and decisions[str(idx)].strip():
                item["internal_decision"] = decisions[str(idx)].strip()
            chosen.append(item)

    if not chosen:
        raise ValueError("Pilih minimal satu temuan validasi untuk diterapkan.")

    findings_block = json.dumps(chosen, ensure_ascii=False, indent=2)
    system_msg = (
        "Anda adalah spesialis kepatuhan SOP/BPP perbankan Indonesia. "
        "Terapkan perbaikan pada draf SOP berdasarkan temuan validasi yang dipilih dan keputusan internal bank. "
        "Jangan menghapus bagian lain yang tidak terdampak. "
        "Kembalikan JSON ketat: {\"title\": \"...\", \"draft_markdown\": \"...\", \"applied_summary\": [\"...\"]}."
    )
    user_msg = (
        f"DRAF SOP SAAT INI:\n{(draft_text or '')[:14000]}\n\n"
        f"TEMUAN VALIDASI & KEPUTUSAN INTERNAL YANG HARUS DITERAPKAN:\n{findings_block}"
    )

    raw_resp = call_llm(
        [{"role": "system", "content": system_msg}, {"role": "user", "content": user_msg}],
        temperature=0.1,
    )
    parsed = extract_json(raw_resp)
    patched_md = ""
    patched_title = title
    applied_summary: list[str] = []
    if isinstance(parsed, dict):
        if isinstance(parsed.get("draft_markdown"), str) and parsed["draft_markdown"].strip():
            patched_md = parsed["draft_markdown"].strip()
        if isinstance(parsed.get("title"), str) and parsed["title"].strip():
            patched_title = parsed["title"].strip()
        if isinstance(parsed.get("applied_summary"), list):
            applied_summary = [str(x) for x in parsed["applied_summary"] if x]

    if not patched_md:
        patched_md = draft_text

    diff_unified = "\n".join(
        difflib.unified_diff(
            (draft_text or "").splitlines(),
            patched_md.splitlines(),
            fromfile="v1_before",
            tofile="v2_after",
            lineterm="",
        )
    )
    return {
        "title": patched_title,
        "draft_markdown": patched_md,
        "draft_html": markdown_to_sop_html(patched_md),
        "diff_unified": diff_unified,
        "applied_summary": applied_summary,
        "applied_findings_count": len(chosen),
        "approval_status": APPROVAL_STATUS_DRAFT,
        "auto_approved": False,
    }
