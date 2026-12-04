"""Inspection Sheet (Lembar Pemeriksaan) Payload Builder.

Reuses SummaryReportPayload (Bahasa Indonesia) and filters to risk-bearing
clauses + missing mandatory clauses, with party-aware Pemohon detection and
Lintasarta-style Nomor formatting.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from typing import Any, Optional

from models.inspection_sheet import InspectionSheetPayload, InspectionSheetRow
from models.summary_report import PartySummary, SummaryReportPayload
from services import pg_service
from services.llm_client import call_llm, extract_json
from services.signature_scanner import SignatureScanResult, scan_document_signatures
from services.summary_report_builder import NOT_SPECIFIED

_INDO_MONTHS = (
    "",
    "Januari",
    "Februari",
    "Maret",
    "April",
    "Mei",
    "Juni",
    "Juli",
    "Agustus",
    "September",
    "Oktober",
    "November",
    "Desember",
)

_LINTASARTA_KEYWORDS = ("lintasarta", "aplikanusa")


def _format_indo_date(dt: datetime) -> str:
    return f"{dt.day} {_INDO_MONTHS[dt.month]} {dt.year}"


def _clean_text(val: Any, fallback: str = "-") -> str:
    txt = str(val or "").strip()
    if not txt or txt == NOT_SPECIFIED or txt.lower() in {"not specified in draft", "n/a", "none", "null"}:
        return fallback
    return txt


def infer_doc_code(doc_type: str, filename: str) -> str:
    """Infer short Indonesian contract type code for Lintasarta LP Nomor."""
    combined = f"{doc_type or ''} {filename or ''}".lower()
    rules = (
        (r"\b(pks|kerja\s*sama|kemitraan|co-?branding)\b", "PKS"),
        (r"\b(nda|non[-\s]*disclosure|kerahasiaan)\b", "NDA"),
        (r"\b(mou|nota\s*kesepahaman|memorandum\s+of\s+understanding)\b", "MOU"),
        (r"\b(msa|master\s+service)\b", "MSA"),
        (r"\b(sla|service\s+level)\b", "SLA"),
        (r"\b(addendum|amandemen|amendment)\b", "ADD"),
        (r"\b(sp|surat\s+perjanjian|po|purchase\s+order)\b", "SP"),
    )
    for pattern, code in rules:
        if re.search(pattern, combined):
            return code
    return "KTR"


def generate_default_lp_nomor(doc_type: str, filename: str) -> str:
    """Generate default Lintasarta LP ID like 001/LA/PKS/24000/2026."""
    year = datetime.now(timezone.utc).year
    doc_code = infer_doc_code(doc_type, filename)
    seq = 1
    try:
        row = pg_service.query_one(
            "SELECT COUNT(*) AS cnt FROM audit_logs "
            "WHERE action_type = 'inspection_sheet_exported' "
            "AND EXTRACT(YEAR FROM timestamp) = %s",
            (year,),
        )
        if row and row.get("cnt") is not None:
            seq = int(row["cnt"]) + 1
    except Exception:
        seq = 1
    return f"{seq:03d}/LA/{doc_code}/24000/{year}"


def _is_lintasarta(name: str) -> bool:
    low = (name or "").lower()
    return any(k in low for k in _LINTASARTA_KEYWORDS)


def detect_pemohon(
    parties: list[PartySummary],
    parsed_results: Optional[dict[str, Any]] = None,
) -> str:
    """Determine Pemohon based on whether Lintasarta is Pihak Pertama or Pihak Kedua."""
    for idx, party in enumerate(parties):
        pname = _clean_text(party.party_name, "")
        if pname and _is_lintasarta(pname):
            label = "Pihak Pertama" if idx == 0 else ("Pihak Kedua" if idx == 1 else f"Pihak Ke-{idx + 1}")
            return f"{label} ({pname})"

    summary = (parsed_results or {}).get("summary") or {}
    if isinstance(summary, dict):
        p1 = _clean_text(summary.get("pihak_pertama"), "")
        p2 = _clean_text(summary.get("pihak_kedua"), "")
        if p1 and _is_lintasarta(p1):
            return f"Pihak Pertama ({p1})"
        if p2 and _is_lintasarta(p2):
            return f"Pihak Kedua ({p2})"
        if p1:
            return f"Pihak Pertama ({p1})"

    if parties:
        first_name = _clean_text(parties[0].party_name, "")
        if first_name:
            return f"Pihak Pertama ({first_name})"

    return "Unit Pemohon Lintasarta"


def _build_deterministic_rows(
    summary_payload: SummaryReportPayload,
    parsed_results: Optional[dict[str, Any]] = None,
) -> list[InspectionSheetRow]:
    """Collect only risk-bearing clauses (High & Medium) plus missing mandatory clauses."""
    rows: list[InspectionSheetRow] = []

    for item in summary_payload.risk_summary.high_risk:
        title_part = f" ({item.title})" if item.title else ""
        summary_txt = f"{item.clause_ref}{title_part}: {item.summary}".strip()
        rec_part = f"\nRekomendasi: {item.recommendation}" if item.recommendation else ""
        note_txt = f"[Risiko Tinggi] {item.clause_ref}: {item.summary}{rec_part}".strip()
        rows.append(
            InspectionSheetRow(
                clause_ref=item.clause_ref,
                risk_rating="High",
                summary_perjanjian=summary_txt,
                catatan_legal=note_txt,
            )
        )

    for item in summary_payload.risk_summary.medium_risk:
        title_part = f" ({item.title})" if item.title else ""
        summary_txt = f"{item.clause_ref}{title_part}: {item.summary}".strip()
        rec_part = f"\nRekomendasi: {item.recommendation}" if item.recommendation else ""
        note_txt = f"[Risiko Menengah] {item.clause_ref}: {item.summary}{rec_part}".strip()
        rows.append(
            InspectionSheetRow(
                clause_ref=item.clause_ref,
                risk_rating="Medium",
                summary_perjanjian=summary_txt,
                catatan_legal=note_txt,
            )
        )

    raw_missing = (parsed_results or {}).get("missing_clauses") or []
    cached_missing = summary_payload.risk_summary.missing_mandatory_clauses
    use_raw_missing = bool(raw_missing) and (
        not cached_missing or all(m.clause_name == "Mandatory Clause" for m in cached_missing)
    )
    if use_raw_missing:
        for mc in raw_missing:
            if not isinstance(mc, dict) or mc.get("dismissed"):
                continue
            cname = str(
                mc.get("clause_title_id")
                or mc.get("clause_title")
                or mc.get("clause_name")
                or mc.get("name")
                or "Klausul Wajib"
            ).strip()
            imp = str(mc.get("severity") or mc.get("importance") or "Medium").strip()
            reason = str(
                mc.get("risk_explanation_id")
                or mc.get("risk_explanation")
                or mc.get("reason")
                or ""
            ).strip()
            sugg = str(
                mc.get("recommendation_id")
                or mc.get("recommendation")
                or mc.get("suggested_text")
                or ""
            ).strip()
            rating = "High" if imp.lower() in {"high", "tinggi", "fatal"} else "Medium"
            summary_txt = f"Klausul Wajib Belum Tercantum: {cname}".strip()
            saran = f"\nSaran Penambahan: {sugg}" if sugg else ""
            note_txt = f"[Klausul Hilang] {reason or cname}{saran}".strip()
            rows.append(
                InspectionSheetRow(
                    clause_ref=cname,
                    risk_rating=rating,
                    summary_perjanjian=summary_txt,
                    catatan_legal=note_txt,
                )
            )
    else:
        for mc in cached_missing:
            rating = "High" if (mc.importance or "").strip().lower() in {"high", "tinggi", "fatal"} else "Medium"
            summary_txt = f"Klausul Wajib Belum Tercantum: {mc.clause_name}".strip()
            saran = f"\nSaran Penambahan: {mc.suggested_text}" if mc.suggested_text else ""
            note_txt = f"[Klausul Hilang] {mc.reason or mc.clause_name}{saran}".strip()
            rows.append(
                InspectionSheetRow(
                    clause_ref=mc.clause_name,
                    risk_rating=rating,
                    summary_perjanjian=summary_txt,
                    catatan_legal=note_txt,
                )
            )

    return rows


def _condense_rows_indonesian(rows: list[InspectionSheetRow]) -> list[InspectionSheetRow]:
    """Use LLM to polish Summary Perjanjian & Catatan Legal into concise Indonesian table rows."""
    if not rows:
        return rows

    compact_input = [
        {
            "idx": i,
            "clause_ref": r.clause_ref,
            "risk_rating": r.risk_rating,
            "raw_summary": r.summary_perjanjian[:450],
            "raw_note": r.catatan_legal[:450],
        }
        for i, r in enumerate(rows[:15])
    ]

    prompt = (
        "Anda adalah Legal Counsel PT Aplikanusa Lintasarta. "
        "Susun ulang daftar temuan risiko kontrak berikut ke dalam format tabel Lembar Pemeriksaan "
        "dalam Bahasa Indonesia yang ringkas, formal, dan jelas untuk dibaca user bisnis LINTASARTA.\n"
        "ATURAN:\n"
        "1. Pertahankan jumlah dan urutan item (berdasarkan idx).\n"
        "2. Jangan mengarang angka, tanggal, atau fakta yang tidak ada pada input.\n"
        "3. `summary_perjanjian`: 1-2 kalimat ringkas tentang apa yang diatur klausul tersebut.\n"
        "4. `catatan_legal`: diawali [Risiko Tinggi] atau [Risiko Menengah] atau [Klausul Hilang], "
        "jelaskan risiko bagi LINTASARTA dan tindak lanjut/rekomendasi singkat.\n"
        "Keluarkan HANYA JSON valid: {\"rows\": [{\"idx\": 0, \"summary_perjanjian\": \"...\", \"catatan_legal\": \"...\"}]}\n\n"
        f"DATA:\n{json.dumps(compact_input, ensure_ascii=False)}"
    )

    try:
        raw = call_llm([{"role": "user", "content": prompt}], temperature=0.1, timeout=60, max_tokens=2400)
        parsed = extract_json(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("rows"), list):
            by_idx = {
                int(item["idx"]): item
                for item in parsed["rows"]
                if isinstance(item, dict) and "idx" in item
            }
            updated: list[InspectionSheetRow] = []
            for i, orig in enumerate(rows):
                cand = by_idx.get(i)
                if cand:
                    s = str(cand.get("summary_perjanjian") or "").strip() or orig.summary_perjanjian
                    n = str(cand.get("catatan_legal") or "").strip() or orig.catatan_legal
                    updated.append(
                        InspectionSheetRow(
                            clause_ref=orig.clause_ref,
                            risk_rating=orig.risk_rating,
                            summary_perjanjian=s,
                            catatan_legal=n,
                        )
                    )
                else:
                    updated.append(orig)
            return updated
    except Exception as e:
        print(f"[InspectionSheet] LLM condense fallback used: {e}")

    return rows


def _build_template_summary_row(
    summary_payload: SummaryReportPayload,
    parsed_results: dict[str, Any],
    risk_rows: list[InspectionSheetRow],
    sig_scan: SignatureScanResult,
) -> InspectionSheetRow:
    """Build the primary numbered Summary Perjanjian + Catatan Legal row matching LP_Template."""
    ov = summary_payload.overview
    doc_type = _clean_text(ov.document_type, "Perjanjian")
    doc_title = _clean_text(ov.document_title, doc_type)
    summary_meta = parsed_results.get("summary") if isinstance(parsed_results.get("summary"), dict) else {}

    points: list[str] = []
    # 1. Jenis & Para Pihak
    if len(summary_payload.parties) >= 2:
        points.append(f"1. {doc_type} antara Pihak Pertama dan Pihak Kedua.")
    else:
        points.append(f"1. {doc_title}.")

    # 2. Tujuan / Pokok Perjanjian
    tujuan = _clean_text(
        summary_meta.get("pokok_perjanjian") or summary_payload.executive_summary,
        "",
    )
    if tujuan and "clauses reviewed." not in tujuan:
        points.append(f"2. Tujuan: {tujuan}")

    # 3. Jangka Waktu
    eff = _clean_text(ov.execution_date, "")
    exp = _clean_text(ov.expiration_renewal_date, "")
    if eff or exp:
        jw_parts = [p for p in [f"berlaku sejak {eff}" if eff else "", f"berakhir/perpanjangan {exp}" if exp else ""] if p]
        points.append(f"3. Jangka Waktu: {', '.join(jw_parts)}.")

    # 4. Hukum yang Berlaku & Penyelesaian Perselisihan
    gov_law = _clean_text(ov.governing_law_jurisdiction, "")
    if gov_law:
        points.append(f"4. Hukum yang Berlaku & Penyelesaian Perselisihan: {gov_law}.")

    # 5+. Ringkasan klausul berisiko / wajib yang perlu perhatian
    next_num = len(points) + 1
    for r in risk_rows[:6]:
        points.append(f"{next_num}. {r.summary_perjanjian}")
        next_num += 1

    # Catatan Legal
    legal_notes: list[str] = [
        "Mohon konfirmasinya apakah semua ketentuan sudah sesuai dengan kesepakatan Para Pihak."
    ]
    if sig_scan.status in {"Belum Ditandatangani", "Tertandatangani Sebagian"}:
        legal_notes.append(f"[Tanda Tangan: {sig_scan.status}] {sig_scan.detail}")
    for r in risk_rows[:6]:
        legal_notes.append(f"• {r.catatan_legal}")

    highest_rating = "High" if any(r.risk_rating == "High" for r in risk_rows) else "Medium"
    return InspectionSheetRow(
        clause_ref="Ringkasan Perjanjian",
        risk_rating=highest_rating,
        summary_perjanjian="\n".join(points),
        catatan_legal="\n\n".join(legal_notes),
    )


def build_inspection_sheet_payload(
    doc_row: dict[str, Any],
    summary_payload: SummaryReportPayload,
    nomor_override: Optional[str] = None,
    pemohon_override: Optional[str] = None,
    use_llm_condense: bool = True,
) -> InspectionSheetPayload:
    """Assemble InspectionSheetPayload in Bahasa Indonesia strictly following LP_Template."""
    ov = summary_payload.overview
    filename = str(doc_row.get("filename") or "Dokumen")
    doc_id = str(doc_row.get("id") or "")
    raw_res = doc_row.get("results_json")
    parsed_results = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
    if not isinstance(parsed_results, dict):
        parsed_results = {}

    doc_type = _clean_text(ov.document_type, "")
    doc_title = _clean_text(ov.document_title, os.path.splitext(filename)[0])
    raw_perihal = f"{doc_type} – {doc_title}" if doc_type and doc_type.lower() not in doc_title.lower() else doc_title
    perihal = raw_perihal.upper()

    if summary_payload.parties:
        party_lines = []
        for idx, p in enumerate(summary_payload.parties):
            pname = _clean_text(p.party_name, "")
            if not pname:
                continue
            label = "Pihak Pertama" if idx == 0 else ("Pihak Kedua" if idx == 1 else f"Pihak Ke-{idx + 1}")
            party_lines.append(f'- {pname} ("{label}")')
        para_pihak = "\n".join(party_lines) if party_lines else "-"
    else:
        para_pihak = "-"

    nomor = (nomor_override or "").strip() or generate_default_lp_nomor(doc_type, filename)
    tanggal = _clean_text(ov.execution_date, "") or _format_indo_date(datetime.now(timezone.utc))

    raw_pemohon = (pemohon_override or "").strip() or detect_pemohon(summary_payload.parties, parsed_results)
    pemohon = raw_pemohon if raw_pemohon.lower().startswith("divisi/bagian") else f"Divisi/Bagian : {raw_pemohon}"

    sig_scan = scan_document_signatures(doc_id, filename)

    keterangan_lines = ["- Perjanjian ini telah diketahui dan disetujui oleh user LINTASARTA."]
    if sig_scan.status:
        detail_suffix = f" ({sig_scan.detail})" if sig_scan.detail and sig_scan.detail != sig_scan.status else ""
        keterangan_lines.append(f"- Status Tanda Tangan: {sig_scan.status}{detail_suffix}")
    keterangan = "\n".join(keterangan_lines)

    risk_rows = _build_deterministic_rows(summary_payload, parsed_results)
    if use_llm_condense and risk_rows:
        risk_rows = _condense_rows_indonesian(risk_rows)

    template_row = _build_template_summary_row(summary_payload, parsed_results, risk_rows, sig_scan)

    return InspectionSheetPayload(
        perihal=perihal,
        para_pihak=para_pihak,
        nomor=nomor,
        tanggal=tanggal,
        pemohon=pemohon,
        keterangan=keterangan,
        signature_status=sig_scan.status,
        signature_detail=sig_scan.detail,
        rows=[template_row],
    )
