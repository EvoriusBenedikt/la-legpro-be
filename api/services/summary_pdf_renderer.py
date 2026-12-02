"""WeasyPrint HTML-to-PDF Renderer for Contract Summary Reports.

Security:
- Jinja2 Environment uses autoescape=True so contract text cannot inject HTML/scripts.
- Custom url_fetcher blocks all outbound HTTP/HTTPS/FTP requests (SSRF prevention).
- Always run inside asyncio.to_thread(...) from async FastAPI handlers.
"""
from __future__ import annotations

import hashlib
import os
import re
from typing import Literal, Optional

from jinja2 import Environment, FileSystemLoader, select_autoescape

from models.summary_report import SummaryReportPayload

BASE_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TEMPLATES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "templates")
SUMMARY_STORAGE_DIR = os.path.join(BASE_DIR, "data", "summary_reports")
NOT_SPECIFIED = "Not specified in draft"

_jinja_env = Environment(
    loader=FileSystemLoader(TEMPLATES_DIR),
    autoescape=select_autoescape(["html", "xml"], default_for_string=True, default=True),
)

REPORT_LABELS: dict[str, dict[str, str]] = {
    "id": {
        "brand_kicker": "RINGKASAN EKSEKUTIF KONTRAK · LEGAL ANALYZER",
        "confidential_header": "RAHASIA · LEGAL ANALYZER",
        "generated_at": "Dibuat pada",
        "page": "Halaman",
        "of": "dari",
        "sec_1": "1. Ringkasan & Metadata Dokumen",
        "sec_2": "2. Para Pihak, Hak, Kewajiban & Penandatangan",
        "sec_3": "3. Ringkasan Eksekutif",
        "sec_4": "4. Matriks Klausul & Kutipan Regulasi",
        "sec_5": "5. Ringkasan Risiko & Klausul Wajib yang Hilang",
        "sec_6": "6. Tenggat Waktu & Milestone Kontraktual",
        "sec_7": "7. Langkah Selanjutnya & Daftar Periksa Persetujuan",
        "doc_type": "Jenis Dokumen",
        "governing_law": "Hukum yang Berlaku & Yurisdiksi",
        "exec_date": "Tanggal Penandatanganan",
        "exp_date": "Tanggal Berakhir / Perpanjangan",
        "active_refs": "Basis Referensi Aktif",
        "ref_title": "Judul Referensi",
        "ref_type": "Sumber",
        "ref_status": "Status",
        "ref_fetched": "Diambil Pada",
        "signatory": "Penandatangan",
        "signatory_title": "Jabatan",
        "rights": "Hak Utama",
        "obligations": "Kewajiban Inti",
        "col_clause": "Klausul",
        "col_page": "Hal.",
        "col_risk": "Risiko",
        "col_summary": "Ringkasan & Kutipan",
        "col_rec": "Rekomendasi",
        "no_clauses": "Belum ada klausul yang dianalisis.",
        "high_risk_group": "Risiko Tinggi",
        "medium_risk_group": "Risiko Menengah",
        "low_risk_group": "Risiko Rendah / Sesuai",
        "missing_clauses": "Klausul Wajib yang Hilang",
        "missing_name": "Klausul",
        "missing_reason": "Alasan & Saran",
        "col_trigger": "Tanggal / Pemicu",
        "col_event": "Tenggat / Peristiwa",
        "col_owner": "Penanggung Jawab",
        "col_action": "Tindakan Wajib",
        "col_source": "Sumber",
        "no_deadlines": "Tidak ada tenggat eksplisit dalam draf",
        "next_revisions": "Revisi Hukum Segera",
        "next_verification": "Verifikasi Internal (Keuangan / InfoSec / Operasional)",
        "next_signoff": "Daftar Periksa Sebelum Penandatanganan",
        "prepared_by": "Disusun oleh",
        "reviewer_name": "Peninjau / Kepala Departemen",
        "not_specified_label": "Tidak tercantum dalam draf",
    },
    "en": {
        "brand_kicker": "CONTRACT EXECUTIVE SUMMARY · LEGAL ANALYZER",
        "confidential_header": "CONFIDENTIAL · LEGAL ANALYZER",
        "generated_at": "Generated at",
        "page": "Page",
        "of": "of",
        "sec_1": "1. Document Overview & Metadata",
        "sec_2": "2. Parties, Rights, Obligations & Signatories",
        "sec_3": "3. Executive Summary",
        "sec_4": "4. Clause-by-Clause Matrix & Citations",
        "sec_5": "5. Risk Summary & Missing Mandatory Clauses",
        "sec_6": "6. Contractual Deadlines & Milestones",
        "sec_7": "7. Next Steps & Pre-Signing Sign-off Checklist",
        "doc_type": "Document Type",
        "governing_law": "Governing Law & Jurisdiction",
        "exec_date": "Execution Date",
        "exp_date": "Expiration / Renewal Date",
        "active_refs": "Active Reference Base",
        "ref_title": "Reference Title",
        "ref_type": "Source",
        "ref_status": "Status",
        "ref_fetched": "Fetched At",
        "signatory": "Signatory",
        "signatory_title": "Title",
        "rights": "Primary Rights",
        "obligations": "Core Obligations",
        "col_clause": "Clause",
        "col_page": "Page",
        "col_risk": "Risk",
        "col_summary": "Summary & Citations",
        "col_rec": "Recommendation",
        "no_clauses": "No clauses analyzed yet.",
        "high_risk_group": "High Risk",
        "medium_risk_group": "Medium Risk",
        "low_risk_group": "Low Risk / Compliant",
        "missing_clauses": "Missing Mandatory Clauses",
        "missing_name": "Clause",
        "missing_reason": "Reason & Suggestion",
        "col_trigger": "Date / Trigger",
        "col_event": "Event / Deadline",
        "col_owner": "Responsible Party",
        "col_action": "Required Action",
        "col_source": "Source",
        "no_deadlines": "No explicit deadlines specified in draft",
        "next_revisions": "Immediate Legal Revisions",
        "next_verification": "Internal Verification (Finance / InfoSec / Ops)",
        "next_signoff": "Pre-Signing Sign-off Checklist",
        "prepared_by": "Prepared by",
        "reviewer_name": "Approver / Department Head",
        "not_specified_label": "Not specified in draft",
    },
}


def _strict_no_network_fetcher(url: str, *args, **kwargs):
    """Block all outbound network fetches from WeasyPrint to prevent SSRF."""
    if url.startswith("data:"):
        import weasyprint
        return weasyprint.default_url_fetcher(url, *args, **kwargs)
    raise ValueError(f"Blocked external/file URL fetch in summary PDF renderer: {url}")


def _css_safe_string(text: str) -> str:
    return re.sub(r'["\\\r\n]+', " ", text or "").strip()[:90]


def render_summary_pdf_bytes(
    payload: SummaryReportPayload,
    language: Literal["id", "en"],
    include_sections: list[int],
    prepared_by: Optional[str] = None,
    reviewer_name: Optional[str] = None,
) -> bytes:
    """Render SummaryReportPayload to PDF bytes via Jinja2 + WeasyPrint."""
    import weasyprint  # lazy import so app startup doesn't require it until export

    labels = REPORT_LABELS.get(language, REPORT_LABELS["id"])
    template = _jinja_env.get_template("summary_report.html")
    html_str = template.render(
        payload=payload,
        language=language,
        labels=labels,
        include_sections=set(include_sections or [1, 2, 3, 4, 5, 6, 7]),
        prepared_by=(prepared_by or "").strip() or None,
        reviewer_name=(reviewer_name or "").strip() or None,
        not_specified=NOT_SPECIFIED,
        doc_title_css=_css_safe_string(payload.overview.document_title),
    )
    return weasyprint.HTML(string=html_str, url_fetcher=_strict_no_network_fetcher).write_pdf()


def get_or_render_cached_pdf(
    report_id: str,
    doc_id: str,
    summary_id: str,
    payload: SummaryReportPayload,
    language: Literal["id", "en"],
    include_sections: list[int],
    prepared_by: Optional[str] = None,
    reviewer_name: Optional[str] = None,
) -> tuple[bytes, str]:
    """Return (pdf_bytes, relative_object_key), serving cached file when options match."""
    norm_sections = sorted(set(s for s in (include_sections or [1, 2, 3, 4, 5, 6, 7]) if 1 <= s <= 7))
    opt_sig = hashlib.sha256(
        f"{norm_sections}|{(prepared_by or '').strip()}|{(reviewer_name or '').strip()}".encode("utf-8")
    ).hexdigest()[:12]

    safe_report = re.sub(r"[^A-Za-z0-9_-]", "_", report_id)
    safe_doc = re.sub(r"[^A-Za-z0-9_-]", "_", doc_id)
    safe_sum = re.sub(r"[^A-Za-z0-9_-]", "_", summary_id)

    rel_key = f"summary_reports/{safe_report}/{safe_doc}/{safe_sum}_{opt_sig}.pdf"
    abs_path = os.path.join(BASE_DIR, "data", rel_key)

    if os.path.exists(abs_path):
        with open(abs_path, "rb") as f:
            return f.read(), rel_key

    pdf_bytes = render_summary_pdf_bytes(
        payload=payload,
        language=language,
        include_sections=norm_sections,
        prepared_by=prepared_by,
        reviewer_name=reviewer_name,
    )
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    with open(abs_path, "wb") as f:
        f.write(pdf_bytes)
    return pdf_bytes, rel_key
