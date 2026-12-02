"""Unit tests for SOP DOCX template inspection, section splitting, and DOCX export."""
from __future__ import annotations

import io
import docx
from docx.shared import Cm, Pt

from services.sop_template_engine import (
    DRAFT_HEADER_TEXT,
    export_compliance_matrix_docx,
    export_sop_docx,
    extract_docx_sections,
    inspect_docx_template,
    markdown_to_sop_html,
)


def _make_synthetic_bank_template(path) -> str:
    doc = docx.Document()
    for sec in doc.sections:
        sec.page_width = Cm(21.0)
        sec.page_height = Cm(29.7)
        sec.top_margin = Cm(2.5)
    normal = doc.styles["Normal"]
    normal.font.name = "Calibri"
    normal.font.size = Pt(11)

    tbl = doc.add_table(rows=2, cols=2)
    tbl.rows[0].cells[0].text = "Nomor Dokumen"
    tbl.rows[0].cells[1].text = "[NOMOR_DOKUMEN]"
    tbl.rows[1].cells[0].text = "Nama SOP"
    tbl.rows[1].cells[1].text = "[NAMA_SOP]"

    doc.add_heading("BAB I PENDAHULUAN", level=1)
    doc.add_paragraph("1.1 Tujuan")
    doc.add_paragraph("[ISI_TUJUAN]")
    doc.add_heading("BAB II KETENTUAN UMUM", level=1)
    doc.add_paragraph("2.1 Kebijakan Dasar")

    out_path = str(path)
    doc.save(out_path)
    return out_path


def test_inspect_docx_template_extracts_headings_tables_and_placeholders(tmp_path):
    tpl_path = _make_synthetic_bank_template(tmp_path / "bank_template.docx")
    info = inspect_docx_template(tpl_path)

    heading_texts = [h["text"] for h in info["headings"]]
    assert "BAB I PENDAHULUAN" in heading_texts
    assert "1.1 Tujuan" in heading_texts
    assert len(info["tables"]) == 1
    assert info["tables"][0]["is_metadata_table"] is True
    assert "[NAMA_SOP]" in info["placeholders"]
    assert "[NOMOR_DOKUMEN]" in info["placeholders"]
    assert info["styles"]["font_name"] == "Calibri"
    assert "BAB I PENDAHULUAN" in info["outline_text"]


def test_extract_docx_sections_splits_deterministically():
    sop_text = (
        "1. Tujuan\nMenjamin keamanan data nasabah.\n\n"
        "2. Ruang Lingkup\nBerlaku untuk seluruh unit TI.\n\n"
        "3. Backup Data\nBackup dilakukan setiap 7 hari."
    )
    sections = extract_docx_sections(sop_text, is_file=False)
    assert len(sections) == 3
    assert sections[0]["section_id"] == "S1"
    assert sections[1]["section_id"] == "S2"
    assert sections[2]["section_id"] == "S3"
    assert "Backup dilakukan setiap 7 hari." in sections[2]["raw"]


def test_export_sop_docx_with_template_and_draft_banner(tmp_path):
    tpl_path = _make_synthetic_bank_template(tmp_path / "bank_template.docx")
    md = "## BAB I PENDAHULUAN\n\n### 1.1 Tujuan\n\nMenetapkan standar keamanan informasi."
    out_bytes = export_sop_docx(
        md,
        template_path=tpl_path,
        title="SOP Keamanan Informasi",
        metadata={"document_number": "SOP-TI-001-DRAFT"},
    )
    assert out_bytes.startswith(b"PK\x03\x04")

    opened = docx.Document(io.BytesIO(out_bytes))
    header_text = "\n".join(p.text for p in opened.sections[0].header.paragraphs)
    assert DRAFT_HEADER_TEXT in header_text

    # Notice box + metadata table preserved and placeholders filled
    all_table_text = "\n".join(
        cell.text
        for tbl in opened.tables
        for row in tbl.rows
        for cell in row.cells
    )
    assert "DRAFT — MEMERLUKAN PERSETUJUAN" in all_table_text
    assert "SOP Keamanan Informasi" in all_table_text
    assert "SOP-TI-001-DRAFT" in all_table_text

    body_text = "\n".join(p.text for p in opened.paragraphs)
    assert "Menetapkan standar keamanan informasi." in body_text


def test_markdown_to_sop_html_includes_draft_banner():
    html = markdown_to_sop_html("# Judul\n\nIsi SOP", draft_banner=True)
    assert "STATUS: DRAFT — MEMERLUKAN PERSETUJUAN" in html
    assert "<h1>Judul</h1>" in html


def test_export_compliance_matrix_docx_landscape_roundtrip():
    matrix = {
        "title": "Matriks POJK Dummy 99/2025",
        "summary": {"Terpenuhi": 1, "Sebagian": 0, "Belum Diatur": 1, "Perlu Verifikasi": 0},
        "rows": [
            {
                "pasal_ketentuan": "Pasal 5",
                "kewajiban": "Enkripsi data sensitif",
                "dokumen_internal": "SOP Keamanan v1",
                "bagian_sop": "Bab 4",
                "status": "Terpenuhi",
                "bukti_pendukung": "Seluruh data nasabah wajib dienkripsi AES-256.",
                "gap": "-",
                "rekomendasi": "-",
            },
            {
                "pasal_ketentuan": "Pasal 8",
                "kewajiban": "Pelaporan insiden 24 jam",
                "dokumen_internal": "-",
                "bagian_sop": "-",
                "status": "Belum Diatur",
                "bukti_pendukung": "-",
                "gap": "Belum ada SLA pelaporan 24 jam",
                "rekomendasi": "Tambahkan klausul SLA pelaporan 24 jam",
            },
        ],
    }
    out_bytes = export_compliance_matrix_docx(matrix)
    assert out_bytes.startswith(b"PK\x03\x04")
    opened = docx.Document(io.BytesIO(out_bytes))
    assert len(opened.tables) >= 2  # notice box + matrix table
    header_text = "\n".join(p.text for p in opened.sections[0].header.paragraphs)
    assert DRAFT_HEADER_TEXT in header_text
