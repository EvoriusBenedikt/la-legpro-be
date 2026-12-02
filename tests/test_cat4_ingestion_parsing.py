"""Case 18: Ingestion & Parsing tests using synthetic in-memory/temp PDF & DOCX fixtures."""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

import docx
import fitz
import pytest

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
PARSER_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "parser")
for p in (API_DIR, PARSER_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

os.environ.setdefault("JWT_SECRET", "test-secret-key-cat4")

from pdf_parser import LegalChunker
from internal_docs import _extract_docx_text
from services.rag_service import extract_text_hybrid


def test_digital_pdf_table_extraction_and_chunk_hierarchy(tmp_path):
    pdf_path = tmp_path / "synthetic_digital.pdf"
    doc = fitz.open()
    page = doc.new_page()

    # Draw prose + bordered 2x3 table
    page.insert_text((50, 50), "BAB I KETENTUAN UMUM", fontsize=12)
    page.insert_text((50, 75), "Pasal 1", fontsize=11)
    page.insert_text((50, 95), "Kebijakan ini mengatur batas persetujuan transaksi.", fontsize=10)

    # Draw grid lines for table at y=120..200
    x_cols = [50, 200, 350]
    y_rows = [120, 155, 190]
    for y in y_rows:
        page.draw_line((x_cols[0], y), (x_cols[-1], y))
    for x in x_cols:
        page.draw_line((x, y_rows[0]), (x, y_rows[-1]))

    page.insert_text((60, 142), "Jabatan", fontsize=10)
    page.insert_text((210, 142), "Limit", fontsize=10)
    page.insert_text((60, 177), "Direktur", fontsize=10)
    page.insert_text((210, 177), "Rp 50 Miliar", fontsize=10)

    page.insert_text((50, 230), "Ketentuan penutup pasal ini berlaku efektif sejak ditetapkan.", fontsize=10)
    page2 = doc.new_page()
    page2.insert_text((50, 50), "LAMPIRAN I MATRIKS RISIKO.", fontsize=10)
    doc.save(str(pdf_path))
    doc.close()

    with patch("services.rag_service.is_text_readable_llm", return_value=True):
        extracted = extract_text_hybrid(str(pdf_path))
    assert "--- Halaman 1 ---" in extracted
    assert "Jabatan" in extracted
    assert "Rp 50 Miliar" in extracted
    assert "|" in extracted  # Markdown table preserved

    chunker = LegalChunker()
    chunks = chunker.chunk_document(extracted, {"doc_id": "syn-1"})
    assert len(chunks) >= 1
    assert any(c["metadata"].get("pasal_number") == "Pasal 1" for c in chunks)
    assert any("BAB I" in (c["metadata"].get("section_path") or "") or "LAMPIRAN I" in (c["metadata"].get("section_path") or "") for c in chunks)
    assert any(c["metadata"].get("page_start") == 1 for c in chunks)


def test_scanned_pdf_triggers_vlm_ocr(tmp_path):
    pdf_path = tmp_path / "synthetic_scanned.pdf"
    # Create a tiny 10x10 PNG image in memory and embed on page (no digital text)
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 20), 0)
    pix.set_rect(pix.irect, (255, 255, 255))
    img_bytes = pix.tobytes("png")

    doc = fitz.open()
    page = doc.new_page()
    page.insert_image(fitz.Rect(50, 50, 250, 250), stream=img_bytes)
    doc.save(str(pdf_path))
    doc.close()

    with patch("services.rag_service.call_llm_vision", return_value="Pasal 2\nDokumen hasil OCR VLM.") as mock_vlm:
        extracted = extract_text_hybrid(str(pdf_path))

    assert mock_vlm.called
    assert "--- Halaman 1 ---" in extracted
    assert "Dokumen hasil OCR VLM." in extracted


def test_docx_inline_table_and_heading_extraction(tmp_path):
    docx_path = tmp_path / "synthetic_sop.docx"
    d = docx.Document()
    d.add_heading("BAB I Prosedur Pengadaan", level=1)
    d.add_paragraph("Pasal 1 Setiap pengadaan wajib melalui persetujuan berjenjang.")

    tbl = d.add_table(rows=2, cols=2)
    tbl.cell(0, 0).text = "Tier"
    tbl.cell(0, 1).text = "Pejabat"
    tbl.cell(1, 0).text = "Tier 1"
    tbl.cell(1, 1).text = "Manajer"

    d.add_paragraph("Penutup prosedur.")
    d.save(str(docx_path))

    extracted = _extract_docx_text(str(docx_path))
    idx_p1 = extracted.index("Pasal 1")
    idx_tbl = extracted.index("| Tier | Pejabat |")
    idx_p2 = extracted.index("Penutup prosedur.")
    assert idx_p1 < idx_tbl < idx_p2
    assert "| Tier 1 | Manajer |" in extracted
