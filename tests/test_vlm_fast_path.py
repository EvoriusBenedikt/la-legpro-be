"""Unit tests verifying VLM-to-code fast paths skip unnecessary VLM calls."""

import os
import sys
import tempfile
from unittest.mock import patch

import fitz

API_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "api"))
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services import rag_service


def _make_digital_pdf(pages_text: list[str]) -> str:
    fd, path = tempfile.mkstemp(suffix=".pdf")
    os.close(fd)
    doc = fitz.open()
    for txt in pages_text:
        page = doc.new_page()
        page.insert_text((72, 72), txt)
    doc.save(path)
    doc.close()
    return path


def test_digital_pdf_with_short_cover_page_makes_zero_vlm_calls():
    path = _make_digital_pdf([
        "PERJANJIAN KERJA SAMA",  # short cover page (< 80 chars, no images)
        "Pasal 1 Definisi. Para Pihak sepakat bahwa perjanjian ini tunduk pada hukum Republik Indonesia dan berlaku efektif sejak tanggal penandatanganan.",
        "Pasal 2 Kewajiban. Pihak Pertama wajib menyediakan layanan sesuai SLA yang disepakati bersama oleh kedua belah pihak.",
    ])
    try:
        with patch("services.rag_service.call_llm_vision") as mock_vlm:
            text = rag_service.extract_text_hybrid(path, force_vlm=False)
            assert mock_vlm.call_count == 0
            assert "Pasal 1 Definisi" in text
            assert "Pasal 2 Kewajiban" in text
    finally:
        if os.path.exists(path):
            os.remove(path)


def test_compliance_extract_text_multi_format_uses_smart_routing_even_when_use_ocr_true():
    from routers import compliance

    with patch("services.rag_service.extract_text_hybrid", return_value="extracted") as mock_hyb:
        out = compliance.extract_text_multi_format("dummy.pdf", "contract.pdf", use_ocr=True)
        assert out == "extracted"
        mock_hyb.assert_called_once_with("dummy.pdf", force_vlm=False)


def test_autonomous_non_contractual_chunk_filter():
    from routers import compliance

    # Customs HS code tariff row should be filtered out for domestic logistics fleet clause
    assert compliance._is_non_contractual_chunk(
        "1035 8704.42.21 - - - - - Lori (truk) berpendingin g.v.w. tidak melebihi 6 t",
        "PIHAK KEDUA wajib menyediakan 25 unit truk berpendingin kapasitas 5 ton.",
    ) is True
    # Bank liquidation chunk should be filtered out for routine invoice reconciliation
    assert compliance._is_non_contractual_chunk(
        "nama dan alamat Tim Likuidasi; tata cara pengajuan tagihan",
        "Rekonsiliasi Surat Jalan dilakukan setiap tanggal 25 dan pembayaran 30 hari.",
    ) is True
    # Customs HS code chunk should be KEPT if the contract is actually about imports
    assert compliance._is_non_contractual_chunk(
        "1035 8704.42.21 - - - - - Lori (truk) berpendingin",
        "Ketentuan impor barang dan bea masuk sesuai HS code kepabeanan.",
    ) is False
