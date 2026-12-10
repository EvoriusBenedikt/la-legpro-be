"""Inspection Sheet (Lembar Pemeriksaan) Payload Builder.

Generates a structured Lembar Pemeriksaan (Bahasa Indonesia) using:
1. A calibrated Senior Corporate Legal Counsel LLM system prompt.
2. Strict JSON schema validation and deterministic post-processing.
3. Clean deterministic fallback when LLM generation is disabled or fails.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
import re
from typing import Any, Optional

from models.inspection_sheet import (
    DEFAULT_APPROVAL_STATUS,
    DEFAULT_KONFIRMASI_USER,
    DEFAULT_PEMOHON_PLACEHOLDER,
    CatatanLegalItem,
    InspectionSheetMetadata,
    InspectionSheetParty,
    InspectionSheetPayload,
    InspectionSheetRow,
    RiskLevel,
    StructuredInspectionSheetLLMOutput,
    SummaryPerjanjianItem,
)
from models.summary_report import PartySummary, SummaryReportPayload
from services import pg_service
from services.llm_client import call_llm, extract_json
from services.signature_scanner import SignatureScanResult, scan_document_signatures
from services.summary_report_builder import NOT_SPECIFIED, _collect_citations, _split_pasal_ref

logger = logging.getLogger(__name__)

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
_DEFAULT_CLIENT_COMPANY = "PT Aplikanusa Lintasarta"
_DEFAULT_CLIENT_ROLE = "Pihak Pertama"

_RISK_SEVERITY_ORDER: dict[str, int] = {
    "Tinggi": 0,
    "Menengah": 1,
    "Rendah": 2,
}

_LEADING_BULLET_RE = re.compile(r"^\s*(?:[•\-\*▪◦]+|\d+[\.\)])\s*")
_SIG_MENTION_RE = re.compile(
    r"(?:status\s+tanda\s+tangan|belum\s+ditandatangani|tertantangani|tertandatangani|signature\s+status)",
    re.IGNORECASE,
)
_TOC_ONLY_RE = re.compile(r"^pasal\s+\d+\s+mengatur\s+(?:tentang\s+)?", re.IGNORECASE)


def _format_indo_date(dt: datetime) -> str:
    return f"{dt.day} {_INDO_MONTHS[dt.month]} {dt.year}"


def _clean_text(val: Any, fallback: str = "-") -> str:
    txt = str(val or "").strip()
    if not txt or txt == NOT_SPECIFIED or txt.lower() in {"not specified in draft", "n/a", "none", "null"}:
        return fallback
    return txt


def _strip_leading_bullet(text: str) -> str:
    return _LEADING_BULLET_RE.sub("", (text or "").strip()).strip()


def _normalize_risk_level(val: Any) -> RiskLevel:
    low = str(val or "").strip().lower()
    if low in {"tinggi", "high", "fatal", "critical", "kritis"}:
        return "Tinggi"
    if low in {"rendah", "low", "minor"}:
        return "Rendah"
    return "Menengah"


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


def detect_client_context(
    parties: list[PartySummary],
    parsed_results: Optional[dict[str, Any]] = None,
) -> tuple[str, str]:
    """Detect (client_company, client_role) from parties or parsed summary."""
    for idx, party in enumerate(parties):
        pname = _clean_text(party.party_name, "")
        if pname and _is_lintasarta(pname):
            raw_role = _clean_text(party.role, "")
            role = (
                raw_role
                if raw_role and raw_role.lower() not in {"party", "pihak"}
                else ("Pihak Pertama" if idx == 0 else ("Pihak Kedua" if idx == 1 else f"Pihak Ke-{idx + 1}"))
            )
            return pname, role

    summary = (parsed_results or {}).get("summary") or {}
    if isinstance(summary, dict):
        p1 = _clean_text(summary.get("pihak_pertama"), "")
        p2 = _clean_text(summary.get("pihak_kedua"), "")
        if p1 and _is_lintasarta(p1):
            return p1, "Pihak Pertama"
        if p2 and _is_lintasarta(p2):
            return p2, "Pihak Kedua"

    return _DEFAULT_CLIENT_COMPANY, _DEFAULT_CLIENT_ROLE


def detect_pemohon(
    parties: list[PartySummary],
    parsed_results: Optional[dict[str, Any]] = None,
) -> str:
    """Return explicit internal business division if present, else placeholder."""
    summary = (parsed_results or {}).get("summary") or {}
    if isinstance(summary, dict):
        for key in ("pemohon_divisi", "divisi_pemohon", "unit_pemohon", "pemohon"):
            cand = _clean_text(summary.get(key), "")
            if cand and _is_valid_pemohon_divisi(cand, _DEFAULT_CLIENT_COMPANY):
                return cand
    return DEFAULT_PEMOHON_PLACEHOLDER


def _is_valid_pemohon_divisi(val: str, client_company: str) -> bool:
    """Reject empty values, company legal names, or generic party labels."""
    txt = (val or "").strip()
    if not txt:
        return False
    low = txt.lower()
    if low in {
        "pihak pertama",
        "pihak kedua",
        "pt aplikanusa lintasarta",
        "lintasarta",
        client_company.lower(),
        "-",
        "n/a",
        "none",
        "null",
    }:
        return False
    if _is_lintasarta(txt) and ("pt " in low or "pihak pertama" in low or "pihak kedua" in low):
        return False
    return True


def normalize_pemohon_divisi(val: Optional[str], client_company: str = _DEFAULT_CLIENT_COMPANY) -> str:
    cleaned = _clean_text(val, "")
    if cleaned.lower().startswith("divisi/bagian"):
        cleaned = re.sub(r"^divisi/bagian\s*:\s*", "", cleaned, flags=re.IGNORECASE).strip()
    if not _is_valid_pemohon_divisi(cleaned, client_company):
        return DEFAULT_PEMOHON_PLACEHOLDER
    return cleaned


def format_para_pihak(parties: list[InspectionSheetParty]) -> str:
    """Deterministically format Para Pihak with full legal name, aliases, and role."""
    lines: list[str] = []
    for p in parties:
        nama = (p.nama_resmi or "").strip()
        if not nama:
            continue
        aliases = [a.strip() for a in (p.alias or []) if a and a.strip() and a.strip().lower() != nama.lower()]
        peran = (p.peran or "").strip()
        labels: list[str] = [f'"{a}"' for a in aliases]
        if peran:
            labels.append(f'"{peran}"')
        if labels:
            lines.append(f"- {nama} ({' / '.join(labels)})")
        else:
            lines.append(f"- {nama}")
    return "\n".join(lines) if lines else "-"


def format_legal_note(item: CatatanLegalItem) -> str:
    """Format a single CatatanLegalItem deterministically."""
    ref = (item.referensi or "Klausul Tidak Ditemukan").strip()
    gap = _strip_leading_bullet(item.celah_atau_risiko)
    rec = _strip_leading_bullet(item.rekomendasi_konkret)
    dasar = _strip_leading_bullet(getattr(item, "dasar_hukum", "") or "")
    parts = [f"[{ref}]", f"[Risiko {item.risk_level}]"]
    if gap:
        parts.append(gap)
    if rec:
        parts.append(f"Rekomendasi: {rec}")
    if dasar and dasar.lower() not in gap.lower() and dasar.lower() not in rec.lower():
        parts.append(f"(Dasar: {dasar})")
    return " ".join(parts).strip()


def _strip_signature_mentions(text: str) -> str:
    """Remove accidental signature-status sentences from konfirmasi_user or catatan_legal."""
    if not text:
        return ""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    kept = [ln for ln in lines if not _SIG_MENTION_RE.search(ln)]
    return " ".join(kept).strip()


def build_lp_system_prompt(
    client_company: str = _DEFAULT_CLIENT_COMPANY,
    client_role: str = _DEFAULT_CLIENT_ROLE,
) -> str:
    """Build the upgraded Senior Corporate Legal Counsel system prompt."""
    return f"""Anda adalah Senior Corporate Legal Counsel yang mewakili {client_company} ("{client_role}"). Tugas Anda adalah menyusun isi "Lembar Pemeriksaan" atas draf perjanjian secara objektif, substansial, terstruktur, dan berorientasi pada perlindungan hukum serta komersial {client_company}.

ATURAN WAJIB:

1. KEBERPIHAKAN & POSTUR HUKUM
- Seluruh analisis dan rekomendasi HARUS melindungi posisi hukum, komersial, operasional, dan kepatuhan regulasi {client_company}.
- DILARANG merekomendasikan pembatasan hak komersial {client_company} (seperti membatasi hak menjual, memasarkan, atau menyediakan layanan) kecuali secara tegas diwajibkan oleh peraturan perundang-undangan.
- Jika terdapat celah kewajiban pada Pihak Lawan, prioritaskan pengalihan risiko ke Pihak Lawan melalui: pernyataan & jaminan (representations & warranties), ganti rugi (indemnity), penalti/service credit SLA, hak audit, hak suspensi layanan, atau hak pengakhiran sepihak oleh {client_company}.

2. FIELD "KETERANGAN" (`metadata.keterangan_ringkasan` — RINGKASAN EKSEKUTIF PERJANJIAN, MURNI FAKTA)
- Field `metadata.keterangan_ringkasan` berisi 4 sampai 7 poin ringkas (array of string, tanpa tanda bullet di awal string) yang merangkum substansi umum perjanjian secara objektif:
  (a) Latar belakang & tujuan perjanjian (para pihak menyepakati apa untuk apa).
  (b) Ruang lingkup / objek utama layanan, perangkat lunak, atau kerja sama.
  (c) Jangka waktu perjanjian (tanggal mulai s.d. berakhir & mekanisme perpanjangan jika ada).
  (d) Nilai kontrak / skema komersial / biaya / bagi hasil & jadwal/mekanisme pembayaran.
  (e) Keterkaitan dengan perjanjian induk / urutan keberlakuan (order of precedence) apabila berupa Addendum/Amandemen, atau hukum yang berlaku.
- JANGAN mencantumkan sitasi peraturan perundang-undangan, analisis risiko, atau rekomendasi revisi di dalam `keterangan_ringkasan` — seluruh temuan risiko, sitasi regulasi, dan rekomendasi HANYA ditempatkan pada kolom "Catatan Legal".
- Jangan mengarang angka, tanggal, atau fakta yang tidak ada pada input.

3. TABEL KLAUSUL ("PASAL" & "CATATAN LEGAL" — FOKUS HAL YANG PERLU DIPERHATIKAN & DISEPAKATI)
- `summary_perjanjian` (ditampilkan di kolom "Pasal"): Berisi HANYA pasal, ketentuan, atau lampiran spesifik yang perlu diperhatikan, dimitigasi risikonya, atau dikonfirmasi kepada user (jangan menyalin seluruh daftar isi yang tidak memiliki isu/kebutuhan konfirmasi).
- Setiap item pada `summary_perjanjian` WAJIB memuat substansi konkret (angka, jangka waktu, cakupan, atau referensi lampiran/schedule aktual dari draf). DILARANG menulis ringkasan kosong bertipe daftar isi seperti "Pasal 6 mengatur jangka waktu perjanjian" atau "[Belum Diatur dalam Draf]" tanpa menyebutkan isi/angka/ketentuan aktual.
- DILARANG mengulang judul perjanjian atau identitas Para Pihak yang sudah tercantum di header.
- Setiap catatan legal (`catatan_legal`) WAJIB bergaya memo hukum lengkap dengan 5 elemen:
  (a) Referensi pasal/lampiran spesifik (contoh: "Pasal 6", "Lampiran SLA") atau "Klausul Tidak Ditemukan" jika klausul penting absen dari draf.
  (b) Tingkat risiko yang terkalibrasi secara ketat sesuai Rubrik Aturan 4.
  (c) Dasar hukum / sitasi regulasi lengkap pada field `dasar_hukum` dan di dalam uraian jika relevan.
  (d) Identifikasi celah konkret pada teks draf saat ini (mengapa berisiko bagi {client_company}).
  (e) Rekomendasi revisi klausul yang konkret dan langsung dapat dituangkan oleh drafter.
- WAJIB SITASI REGULASI LENGKAP & AKURAT:
  * Setiap kali merujuk peraturan perundang-undangan, WAJIB menuliskan jenis, nomor lengkap, tahun, nama ringkas (jika lazim), dan pasal/ayat yang dirujuk (contoh: "UU No. 27 Tahun 2022 tentang Pelindungan Data Pribadi (UU PDP) Pasal 20 & Pasal 56", "POJK No. 11/POJK.03/2022 Pasal 14", "PP No. 71 Tahun 2019 (PP PSTE) Pasal 14", "KUHPerdata Pasal 1320").
  * DILARANG keras menuliskan sitasi yang terpotong, kabur, atau generik seperti "PERATURAN Nomor 14", "POJK 62", "UU Nomor 27", atau "sesuai peraturan yang berlaku" tanpa menyebutkan jenis, nomor lengkap, dan tahun regulasinya.
  * Jika suatu catatan didasarkan pada praktik tata kelola kontrak korporasi atau kebijakan internal (bukan peraturan perundang-undangan), tuliskan secara eksplisit (misalnya: "Praktik Tata Kelola Kontrak Korporasi / Kebijakan Internal {client_company}") dan JANGAN mengarang nomor regulasi.
- DILARANG menulis rekomendasi sirkular/tautologis seperti "atur secara jelas dalam perjanjian" atau "pastikan kewajiban tetap diatur". Sebutkan substansi yang harus ditambahkan (contoh untuk ketenagakerjaan: penegasan hubungan independen/non-afiliasi, tanggung jawab penuh Pihak Lawan atas upah/BPJS/kepatuhan UU Ketenagakerjaan personelnya, dan klausul ganti rugi/indemnity apabila timbul tuntutan ketenagakerjaan terhadap {client_company}).
- Pastikan setiap catatan terkait klausul tertentu terhubung melalui `related_summary_id` yang sesuai dengan `id` pada `summary_perjanjian` agar penomoran Catatan Legal paralel dengan Summary Perjanjian.

4. RUBRIK TINGKAT RISIKO (WAJIB DIKALIBRASI — JANGAN PUKUL RATA)
Klasifikasikan setiap temuan secara independen ke dalam tepat satu kategori ("Tinggi", "Menengah", atau "Rendah"):
- "Tinggi":
  * Paparan finansial/liabilitas besar atau ketiadaan batas tanggung jawab (limitation of liability) dan/atau indemnity.
  * Ketiadaan atau kelemahan substansial pada klausul pelindungan data pribadi (UU PDP), kerahasiaan data, keamanan informasi, hak audit, pelaporan insiden keamanan/kebocoran data, jaminan bebas malware, atau pengembalian/pemusnahan data pada perjanjian pengolahan data/IT.
  * Ketiadaan ketentuan komersial inti (harga, skema pembayaran, bagi hasil) atau kepemilikan HKI pada perjanjian komersial/kolaborasi produk.
  * Risiko ketidakpatuhan regulasi berat atau kewajiban sepihak yang merugikan {client_company} secara material.
- "Menengah":
  * Ketidakjelasan ruang lingkup operasional, integrasi teknis, atau parameter/penalti SLA.
  * Jangka waktu tidak pasti, melebihi 2 tahun tanpa evaluasi, atau perpanjangan otomatis tanpa persetujuan tertulis.
  * Mekanisme pengakhiran tidak seimbang, pengakhiran tanpa kesalahan (termination for convenience) tanpa batasan yang wajar, atau ketiadaan peringatan bertahap (cure period).
  * Kewajiban ketenagakerjaan, subkontraktor, atau pihak ketiga yang belum tegas.
- "Rendah":
  * Penyempurnaan redaksional, konsistensi definisi/istilah, atau penomoran pasal.
  * Penyesuaian jangka waktu pemberitahuan administratif (misalnya batas notifikasi tertulis force majeure maksimal 7 hari kalender dan ambang batas pengakhiran force majeure >30 hari).
  * Perbaikan minor lain yang tidak berdampak material terhadap risiko hukum atau komersial.

5. METADATA, KONSISTENSI ISTILAH, & ANTI-DUPLIKASI
- Para Pihak: Cantumkan nama badan hukum lengkap beserta seluruh sebutan/alias/merek yang digunakan dalam naskah. Contoh: PT MITRA TEKNOLOGI INDONESIA ("MITRA" / "Pihak Kedua"). Gunakan istilah tersebut secara konsisten di seluruh dokumen.
- Pemohon: Isi HANYA dengan nama Divisi/Unit bisnis internal {client_company} jika tertulis eksplisit dalam dokumen. Jika tidak ditemukan, isi dengan "{DEFAULT_PEMOHON_PLACEHOLDER}". JANGAN pernah mengisi field Pemohon dengan nama badan hukum perusahaan.
- Keterangan:
  * Jangan menyatakan "Perjanjian ini telah diketahui dan disetujui oleh user" apabila dokumen masih berstatus draf/menunggu konfirmasi. Gunakan redaksi netral sesuai status aktual (misalnya: "{DEFAULT_APPROVAL_STATUS}").
  * Cantumkan status tanda tangan HANYA SATU KALI pada field metadata `status_tanda_tangan` (untuk dirender di bagian Keterangan). JANGAN mengulang status tanda tangan di dalam kolom Catatan Legal.

6. FORMAT KELUARAN
Kembalikan HANYA objek JSON valid yang sesuai dengan skema yang ditentukan, tanpa teks pembuka atau penutup di luar JSON."""


_JSON_SCHEMA_INSTRUCTION = """{
  "metadata": {
    "perihal": "string",
    "para_pihak": [
      {
        "nama_resmi": "string",
        "alias": ["string"],
        "peran": "string"
      }
    ],
    "nomor": "string | null",
    "tanggal": "string | null",
    "pemohon_divisi": "string",
    "status_persetujuan_user": "string",
    "status_tanda_tangan": "string",
    "keterangan_ringkasan": ["string (4-7 poin ringkasan faktual substansi perjanjian untuk bagian Keterangan)"]
  },
  "konfirmasi_user": "string",
  "summary_perjanjian": [
    {
      "id": 1,
      "referensi": "string (contoh: 'Pasal 2', 'Lampiran SLA', 'Ketentuan Komersial')",
      "topik": "string",
      "ringkasan_substantif": "string"
    }
  ],
  "catatan_legal": [
    {
      "id": 1,
      "referensi": "string (contoh: 'Pasal 6', 'Lampiran SLA', 'Klausul Tidak Ditemukan')",
      "related_summary_id": "integer | null",
      "risk_level": "Tinggi | Menengah | Rendah",
      "dasar_hukum": "string (sitasi regulasi lengkap: jenis, nomor, tahun, & pasal; atau 'Praktik Tata Kelola Kontrak Korporasi' jika bukan regulasi)",
      "celah_atau_risiko": "string",
      "rekomendasi_konkret": "string"
    }
  ]
}"""


def _extract_party_aliases(raw_name: str) -> tuple[str, list[str]]:
    """Split 'PT Dompet Nusantara Pay (DanaNusa)' into ('PT Dompet Nusantara Pay', ['DanaNusa'])."""
    text = (raw_name or "").strip()
    match = re.match(r"^(.*?)\s*\(([^)]+)\)\s*$", text)
    if not match:
        return text, []
    base = match.group(1).strip()
    inside = match.group(2).strip()
    aliases = [a.strip().strip('"\'') for a in re.split(r"[/,;]", inside) if a.strip()]
    return base or text, aliases


def _build_deterministic_structured_output(
    summary_payload: SummaryReportPayload,
    parsed_results: dict[str, Any],
    sig_scan: SignatureScanResult,
    client_company: str,
) -> StructuredInspectionSheetLLMOutput:
    """Build StructuredInspectionSheetLLMOutput deterministically without an LLM call."""
    ov = summary_payload.overview
    doc_type = _clean_text(ov.document_type, "")
    doc_title = _clean_text(ov.document_title, "Perjanjian")
    perihal = f"{doc_type} – {doc_title}" if doc_type and doc_type.lower() not in doc_title.lower() else doc_title

    parties_out: list[InspectionSheetParty] = []
    for idx, p in enumerate(summary_payload.parties):
        raw_name = _clean_text(p.party_name, "")
        if not raw_name:
            continue
        nama_resmi, aliases = _extract_party_aliases(raw_name)
        peran = (p.role or "").strip() or (
            "Pihak Pertama" if idx == 0 else ("Pihak Kedua" if idx == 1 else f"Pihak Ke-{idx + 1}")
        )
        parties_out.append(InspectionSheetParty(nama_resmi=nama_resmi, alias=aliases, peran=peran))

    sig_text = ""
    if sig_scan.status:
        detail_suffix = f" ({sig_scan.detail})" if sig_scan.detail and sig_scan.detail != sig_scan.status else ""
        sig_text = f"{sig_scan.status}{detail_suffix}"

    keterangan_bullets: list[str] = []
    exec_sum = _clean_text(summary_payload.executive_summary, "")
    if exec_sum:
        keterangan_bullets.append(exec_sum)
    if _clean_text(ov.execution_date, "") or _clean_text(ov.expiration_renewal_date, ""):
        start_d = _clean_text(ov.execution_date, "-")
        end_d = _clean_text(ov.expiration_renewal_date, "-")
        keterangan_bullets.append(f"Jangka waktu / tanggal efektif: {start_d} s.d. {end_d}")
    if _clean_text(ov.governing_law_jurisdiction, ""):
        keterangan_bullets.append(f"Hukum yang berlaku & yurisdiksi: {ov.governing_law_jurisdiction}")

    metadata = InspectionSheetMetadata(
        perihal=perihal.upper(),
        para_pihak=parties_out,
        nomor=None,
        tanggal=_clean_text(ov.execution_date, "") or None,
        pemohon_divisi=detect_pemohon(summary_payload.parties, parsed_results),
        status_persetujuan_user=DEFAULT_APPROVAL_STATUS,
        status_tanda_tangan=sig_text,
        keterangan_ringkasan=keterangan_bullets,
    )

    summary_items: list[SummaryPerjanjianItem] = []
    catatan_items: list[CatatanLegalItem] = []

    # Build lookup of raw clause texts & cited regulations from parsed_results
    raw_clause_map: dict[str, dict[str, Any]] = {}
    for idx, c in enumerate(parsed_results.get("results") or [], start=1):
        if isinstance(c, dict):
            raw_pasal = str(
                c.get("pasal") or c.get("clause_ref") or c.get("article") or c.get("clause_number") or ""
            ).strip()
            if raw_pasal:
                raw_clause_map[raw_pasal.lower()] = c
                split_ref, _ = _split_pasal_ref(raw_pasal, idx)
                if split_ref:
                    raw_clause_map[split_ref.lower()] = c

    def _extract_dasar_hukum(item: Any, raw_c: Optional[dict[str, Any]]) -> str:
        # 1. Prefer pre-collected citations on RiskGroupItem
        item_cits = getattr(item, "citations", None) or []
        if isinstance(item_cits, list) and item_cits:
            cleaned = [str(x).strip() for x in item_cits if str(x).strip()]
            if cleaned:
                return "; ".join(cleaned[:4])

        if not raw_c:
            return ""
        # 2. Collect from compliance clause dict (dasar_hukum, pasal_terkait, citation, supporting_regulations)
        collected = _collect_citations(raw_c)
        if collected:
            return "; ".join(collected[:4])

        for key in ("legal_basis", "regulation", "cited_regulation"):
            val = raw_c.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for key in ("regulations", "cited_regulations", "matched_regulations", "references", "law_citations"):
            val = raw_c.get(key)
            if isinstance(val, list) and val:
                parts = []
                for entry in val[:4]:
                    if isinstance(entry, str) and entry.strip():
                        parts.append(entry.strip())
                    elif isinstance(entry, dict):
                        label = entry.get("regulation") or entry.get("title") or entry.get("nomor") or entry.get("name") or ""
                        art = entry.get("article") or entry.get("pasal") or ""
                        if label:
                            parts.append(f"{label} {art}".strip())
                if parts:
                    return "; ".join(parts)
        return ""

    def _add_clause_risk(item: Any, risk_level: RiskLevel) -> None:
        sid = len(summary_items) + 1
        ref = _clean_text(getattr(item, "clause_ref", ""), f"Pasal {sid}")
        raw_c = raw_clause_map.get(ref.lower())
        _, split_title = _split_pasal_ref(str(raw_c.get("pasal") or ""), sid) if raw_c else ("", "")
        title = _clean_text(
            getattr(item, "title", ""),
            split_title or _clean_text((raw_c or {}).get("judul") or (raw_c or {}).get("kategori"), "Ketentuan Perjanjian"),
        )
        raw_clause_text = ""
        if raw_c:
            raw_clause_text = str(
                raw_c.get("teks_asli")
                or raw_c.get("clause_text")
                or raw_c.get("text")
                or raw_c.get("original_text")
                or raw_c.get("ringkasan")
                or ""
            ).strip()[:450]
        summ = _clean_text(getattr(item, "summary", ""), "")
        if not summ and raw_c:
            summ = _clean_text(raw_c.get("analisis") or raw_c.get("ringkasan") or raw_c.get("alasan"), "")
        summary_body = raw_clause_text or summ or f"Ketentuan terkait {title.lower()} dalam draf perjanjian."
        risk_gap = summ or f"Ketentuan pada {ref} berpotensi menimbulkan risiko hukum/komersial bagi {client_company}."
        rec = _clean_text(getattr(item, "recommendation", ""), "")
        if not rec and raw_c:
            rec = _clean_text(raw_c.get("rekomendasi") or raw_c.get("saran_revisi"), "")
        dasar = _extract_dasar_hukum(item, raw_c)
        summary_items.append(
            SummaryPerjanjianItem(
                id=sid,
                referensi=ref,
                topik=title,
                ringkasan_substantif=summary_body,
            )
        )
        cid = len(catatan_items) + 1
        catatan_items.append(
            CatatanLegalItem(
                id=cid,
                referensi=ref,
                related_summary_id=sid,
                risk_level=risk_level,
                dasar_hukum=dasar,
                celah_atau_risiko=risk_gap,
                rekomendasi_konkret=rec or f"Lakukan penyesuaian klausul untuk melindungi posisi hukum {client_company}.",
            )
        )

    for item in summary_payload.risk_summary.high_risk:
        _add_clause_risk(item, "Tinggi")
    for item in summary_payload.risk_summary.medium_risk:
        _add_clause_risk(item, "Menengah")

    raw_missing = parsed_results.get("missing_clauses") or []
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
            imp = _normalize_risk_level(mc.get("severity") or mc.get("importance") or "Menengah")
            reason = str(
                mc.get("risk_explanation_id")
                or mc.get("risk_explanation")
                or mc.get("reason")
                or f"Klausul {cname} belum diatur dalam draf."
            ).strip()
            sugg = str(
                mc.get("recommendation_id")
                or mc.get("recommendation")
                or mc.get("suggested_text")
                or f"Tambahkan klausul {cname} yang melindungi {client_company}."
            ).strip()
            catatan_items.append(
                CatatanLegalItem(
                    id=len(catatan_items) + 1,
                    referensi=f"Klausul Tidak Ditemukan ({cname})",
                    related_summary_id=None,
                    risk_level=imp,
                    celah_atau_risiko=reason,
                    rekomendasi_konkret=sugg,
                )
            )
    else:
        for mc in cached_missing:
            imp = _normalize_risk_level(mc.importance or "Menengah")
            catatan_items.append(
                CatatanLegalItem(
                    id=len(catatan_items) + 1,
                    referensi=f"Klausul Tidak Ditemukan ({mc.clause_name})",
                    related_summary_id=None,
                    risk_level=imp,
                    celah_atau_risiko=mc.reason or f"Klausul {mc.clause_name} belum diatur dalam draf.",
                    rekomendasi_konkret=mc.suggested_text
                    or f"Tambahkan klausul {mc.clause_name} yang melindungi {client_company}.",
                )
            )

    return StructuredInspectionSheetLLMOutput(
        metadata=metadata,
        konfirmasi_user=DEFAULT_KONFIRMASI_USER,
        summary_perjanjian=summary_items,
        catatan_legal=catatan_items,
    )


def _generate_structured_lp_with_llm(
    summary_payload: SummaryReportPayload,
    parsed_results: dict[str, Any],
    sig_scan: SignatureScanResult,
    client_company: str,
    client_role: str,
) -> Optional[StructuredInspectionSheetLLMOutput]:
    """Call LLM with the upgraded system prompt and rich contract context."""
    ov = summary_payload.overview
    raw_clauses = parsed_results.get("results") or []
    compact_clauses = []
    if isinstance(raw_clauses, list):
        for idx, c in enumerate(raw_clauses[:35]):
            if not isinstance(c, dict):
                continue
            c_pasal = str(c.get("pasal") or c.get("clause_ref") or c.get("article") or c.get("clause_number") or f"Klausul {idx + 1}")
            split_ref, split_title = _split_pasal_ref(c_pasal, idx + 1)
            compact_clauses.append(
                {
                    "idx": idx + 1,
                    "clause_ref": split_ref or c_pasal,
                    "title": c.get("title") or c.get("clause_title") or split_title or c.get("judul") or c.get("kategori") or "",
                    "text": str(
                        c.get("teks_asli")
                        or c.get("clause_text")
                        or c.get("text")
                        or c.get("original_text")
                        or c.get("ringkasan")
                        or ""
                    )[:600],
                    "risk": c.get("risk_level") or c.get("risk_rating") or c.get("status") or "",
                    "summary": str(c.get("analisis") or c.get("summary") or c.get("ringkasan") or c.get("alasan") or c.get("risk_explanation") or "")[:350],
                    "recommendation": str(c.get("rekomendasi") or c.get("saran_revisi") or c.get("recommendation") or "")[:350],
                    "cited_regulations": _collect_citations(c)
                    or c.get("cited_regulations")
                    or c.get("regulations")
                    or c.get("matched_regulations")
                    or c.get("references")
                    or c.get("legal_basis")
                    or "",
                }
            )

    context_payload = {
        "overview": {
            "document_title": ov.document_title,
            "document_type": ov.document_type,
            "execution_date": ov.execution_date,
            "expiration_renewal_date": ov.expiration_renewal_date,
            "governing_law_jurisdiction": ov.governing_law_jurisdiction,
        },
        "parties": [p.model_dump() for p in summary_payload.parties],
        "executive_summary": summary_payload.executive_summary,
        "signature_status": f"{sig_scan.status} ({sig_scan.detail})" if sig_scan.status else "",
        "risk_summary": {
            "high_risk": [r.model_dump() for r in summary_payload.risk_summary.high_risk],
            "medium_risk": [r.model_dump() for r in summary_payload.risk_summary.medium_risk],
            "low_risk": [r.model_dump() for r in summary_payload.risk_summary.low_risk[:10]],
            "missing_mandatory_clauses": [
                m.model_dump() for m in summary_payload.risk_summary.missing_mandatory_clauses
            ],
        },
        "extracted_clauses": compact_clauses,
    }

    system_prompt = build_lp_system_prompt(client_company=client_company, client_role=client_role)
    user_prompt = (
        "Susun JSON Lembar Pemeriksaan sesuai skema berikut berdasarkan data draf perjanjian di bawah ini.\n\n"
        f"SKEMA JSON WAJIB:\n{_JSON_SCHEMA_INSTRUCTION}\n\n"
        f"DATA DRAF PERJANJIAN:\n{json.dumps(context_payload, ensure_ascii=False)}"
    )

    try:
        raw = call_llm(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.1,
            timeout=90,
            max_tokens=4000,
        )
        parsed = extract_json(raw)
        if not isinstance(parsed, dict):
            return None

        # Coerce risk_level strings safely before Pydantic validation
        if isinstance(parsed.get("catatan_legal"), list):
            for item in parsed["catatan_legal"]:
                if isinstance(item, dict):
                    item["risk_level"] = _normalize_risk_level(item.get("risk_level"))

        return StructuredInspectionSheetLLMOutput.model_validate(parsed)
    except Exception as e:
        logger.warning("[InspectionSheet] LLM structured generation failed, using deterministic fallback: %s", e)
        return None


def postprocess_structured_lp(
    structured: StructuredInspectionSheetLLMOutput,
    *,
    client_company: str = _DEFAULT_CLIENT_COMPANY,
    sig_scan: Optional[SignatureScanResult] = None,
) -> tuple[StructuredInspectionSheetLLMOutput, list[InspectionSheetRow]]:
    """Apply deterministic validation, deduplication, sorting, and row grouping."""
    # 1. Enum & fallback enforcement
    structured.metadata.pemohon_divisi = normalize_pemohon_divisi(
        structured.metadata.pemohon_divisi, client_company=client_company
    )
    if not (structured.metadata.status_persetujuan_user or "").strip():
        structured.metadata.status_persetujuan_user = DEFAULT_APPROVAL_STATUS
    if sig_scan and sig_scan.status and not (structured.metadata.status_tanda_tangan or "").strip():
        detail_suffix = f" ({sig_scan.detail})" if sig_scan.detail and sig_scan.detail != sig_scan.status else ""
        structured.metadata.status_tanda_tangan = f"{sig_scan.status}{detail_suffix}"

    # 2. Deduplication guard: strip signature status from konfirmasi_user, keterangan_ringkasan & catatan_legal
    structured.konfirmasi_user = _strip_signature_mentions(structured.konfirmasi_user) or DEFAULT_KONFIRMASI_USER
    structured.metadata.keterangan_ringkasan = [
        cleaned_b
        for b in (structured.metadata.keterangan_ringkasan or [])
        if (cleaned_b := _strip_signature_mentions(_strip_leading_bullet(b)))
    ]

    cleaned_notes: list[CatatanLegalItem] = []
    for idx, note in enumerate(structured.catatan_legal, start=1):
        note.id = idx
        note.risk_level = _normalize_risk_level(note.risk_level)
        note.referensi = _strip_leading_bullet(note.referensi) or "Klausul Tidak Ditemukan"
        note.dasar_hukum = _strip_signature_mentions(_strip_leading_bullet(getattr(note, "dasar_hukum", "") or ""))
        note.celah_atau_risiko = _strip_signature_mentions(_strip_leading_bullet(note.celah_atau_risiko))
        note.rekomendasi_konkret = _strip_signature_mentions(_strip_leading_bullet(note.rekomendasi_konkret))
        if not note.celah_atau_risiko and not note.rekomendasi_konkret:
            continue
        cleaned_notes.append(note)
    structured.catatan_legal = cleaned_notes

    # 3. Quality warning / logging (non-blocking)
    for s in structured.summary_perjanjian:
        s.ringkasan_substantif = _strip_leading_bullet(s.ringkasan_substantif)
        if _TOC_ONLY_RE.match(s.ringkasan_substantif) and len(s.ringkasan_substantif) < 80:
            logger.warning(
                "[InspectionSheet] Generic TOC-style summary detected for %s: %s",
                s.referensi,
                s.ringkasan_substantif,
            )
    if len(structured.catatan_legal) >= 4:
        distinct_levels = {n.risk_level for n in structured.catatan_legal}
        if len(distinct_levels) == 1:
            logger.warning(
                "[InspectionSheet] Uncalibrated risk levels: all %d findings share '%s'",
                len(structured.catatan_legal),
                next(iter(distinct_levels)),
            )

    # 4. Group catatan_legal by related_summary_id & build table rows
    valid_summary_ids = {s.id for s in structured.summary_perjanjian}
    by_summary: dict[int, list[CatatanLegalItem]] = {s.id: [] for s in structured.summary_perjanjian}
    unmapped_notes: list[CatatanLegalItem] = []

    for note in structured.catatan_legal:
        is_missing = note.related_summary_id is None or "tidak ditemukan" in note.referensi.lower()
        if not is_missing and note.related_summary_id in valid_summary_ids:
            by_summary[note.related_summary_id].append(note)
        else:
            unmapped_notes.append(note)

    rows: list[InspectionSheetRow] = []
    for s in structured.summary_perjanjian:
        mapped = sorted(by_summary.get(s.id, []), key=lambda n: _RISK_SEVERITY_ORDER.get(n.risk_level, 1))
        summary_text = f"{s.id}. {s.referensi} — {s.topik}: {s.ringkasan_substantif}"
        if mapped:
            catatan_text = "\n".join(f"• {format_legal_note(n)}" for n in mapped)
            top_risk = mapped[0].risk_level
        else:
            catatan_text = "Tidak ada catatan khusus."
            top_risk = "Rendah"
        rows.append(
            InspectionSheetRow(
                clause_ref=s.referensi,
                risk_rating=top_risk,
                summary_perjanjian=summary_text,
                catatan_legal=catatan_text,
                notes=mapped,
                is_missing_clauses_row=False,
            )
        )

    if unmapped_notes:
        unmapped_sorted = sorted(unmapped_notes, key=lambda n: _RISK_SEVERITY_ORDER.get(n.risk_level, 1))
        next_num = len(rows) + 1
        rows.append(
            InspectionSheetRow(
                clause_ref="Klausul Tidak Ditemukan",
                risk_rating=unmapped_sorted[0].risk_level,
                summary_perjanjian=f"{next_num}. Klausul Penting yang Belum Diatur dalam Draf",
                catatan_legal="\n".join(f"• {format_legal_note(n)}" for n in unmapped_sorted),
                notes=unmapped_sorted,
                is_missing_clauses_row=True,
            )
        )

    return structured, rows


def build_inspection_sheet_payload(
    doc_row: dict[str, Any],
    summary_payload: SummaryReportPayload,
    nomor_override: Optional[str] = None,
    pemohon_override: Optional[str] = None,
    use_llm_condense: bool = True,
) -> InspectionSheetPayload:
    """Assemble InspectionSheetPayload in Bahasa Indonesia following the upgraded LP spec."""
    ov = summary_payload.overview
    filename = str(doc_row.get("filename") or "Dokumen")
    doc_id = str(doc_row.get("id") or "")
    raw_res = doc_row.get("results_json")
    parsed_results = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
    if not isinstance(parsed_results, dict):
        parsed_results = {}

    doc_type = _clean_text(ov.document_type, "")
    doc_title = _clean_text(ov.document_title, os.path.splitext(filename)[0])
    client_company, client_role = detect_client_context(summary_payload.parties, parsed_results)
    sig_scan = scan_document_signatures(doc_id, filename)

    structured: Optional[StructuredInspectionSheetLLMOutput] = None
    if use_llm_condense:
        structured = _generate_structured_lp_with_llm(
            summary_payload=summary_payload,
            parsed_results=parsed_results,
            sig_scan=sig_scan,
            client_company=client_company,
            client_role=client_role,
        )

    if structured is None:
        structured = _build_deterministic_structured_output(
            summary_payload=summary_payload,
            parsed_results=parsed_results,
            sig_scan=sig_scan,
            client_company=client_company,
        )

    structured, rows = postprocess_structured_lp(
        structured,
        client_company=client_company,
        sig_scan=sig_scan,
    )

    # Resolve final header fields (overrides take precedence)
    raw_perihal = structured.metadata.perihal or (
        f"{doc_type} – {doc_title}" if doc_type and doc_type.lower() not in doc_title.lower() else doc_title
    )
    perihal = raw_perihal.upper()

    para_pihak = format_para_pihak(structured.metadata.para_pihak)
    if para_pihak == "-" and summary_payload.parties:
        fallback_parties = []
        for idx, p in enumerate(summary_payload.parties):
            nama_resmi, aliases = _extract_party_aliases(_clean_text(p.party_name, ""))
            if nama_resmi:
                peran = (p.role or "").strip() or (
                    "Pihak Pertama" if idx == 0 else ("Pihak Kedua" if idx == 1 else f"Pihak Ke-{idx + 1}")
                )
                fallback_parties.append(InspectionSheetParty(nama_resmi=nama_resmi, alias=aliases, peran=peran))
        para_pihak = format_para_pihak(fallback_parties)

    nomor = (
        (nomor_override or "").strip()
        or _clean_text(structured.metadata.nomor, "")
        or generate_default_lp_nomor(doc_type, filename)
    )
    tanggal = (
        _clean_text(structured.metadata.tanggal, "")
        or _clean_text(ov.execution_date, "")
        or _format_indo_date(datetime.now(timezone.utc))
    )

    pemohon_divisi = (
        (pemohon_override or "").strip()
        if (pemohon_override or "").strip()
        else structured.metadata.pemohon_divisi
    )
    pemohon = (
        pemohon_divisi
        if pemohon_divisi.lower().startswith("divisi/bagian")
        else f"Divisi/Bagian: {pemohon_divisi}"
    )

    keterangan_lines = [f"- {item}" for item in (structured.metadata.keterangan_ringkasan or []) if item.strip()]
    if structured.metadata.status_persetujuan_user:
        keterangan_lines.append(f"- {structured.metadata.status_persetujuan_user}")
    if structured.metadata.status_tanda_tangan:
        keterangan_lines.append(f"- Status Tanda Tangan: {structured.metadata.status_tanda_tangan}")
    keterangan = "\n".join(keterangan_lines)

    return InspectionSheetPayload(
        perihal=perihal,
        para_pihak=para_pihak,
        nomor=nomor,
        tanggal=tanggal,
        pemohon=pemohon,
        keterangan=keterangan,
        signature_status=sig_scan.status,
        signature_detail=sig_scan.detail,
        konfirmasi_user=structured.konfirmasi_user,
        rows=rows,
        structured_output=structured,
    )
