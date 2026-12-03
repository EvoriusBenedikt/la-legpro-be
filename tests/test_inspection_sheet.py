"""Unit and router tests for Lembar Pemeriksaan (Inspection Sheet)."""
from __future__ import annotations

import io
import json
import re
from unittest.mock import patch

import docx
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import auth
from routers import inspection_sheets
from models.summary_report import (
    DocumentOverview,
    MissingClauseItem,
    PartySummary,
    RiskGroupItem,
    RiskSummary,
    SummaryReportPayload,
)
from services.inspection_sheet_builder import (
    build_inspection_sheet_payload,
    detect_pemohon,
    generate_default_lp_nomor,
    infer_doc_code,
)
from services.inspection_sheet_docx import render_lp_docx


def _sample_summary_payload() -> SummaryReportPayload:
    return SummaryReportPayload(
        overview=DocumentOverview(
            document_title="Program Co-Branding dan Integrasi Pembayaran Digital",
            document_type="Perjanjian Kerja Sama (PKS)",
            execution_date="5 November 2026",
        ),
        parties=[
            PartySummary(party_name="PT Dompet Nusantara Pay (DanaNusa)", role="Pihak Pertama"),
            PartySummary(party_name="PT Aplikanusa Lintasarta", role="Pihak Kedua"),
        ],
        executive_summary="Perjanjian kerja sama co-branding pembayaran digital dengan 1 risiko tinggi dan 1 risiko menengah.",
        risk_summary=RiskSummary(
            high_risk=[
                RiskGroupItem(
                    clause_ref="Pasal 7",
                    title="Tanggung Jawab & Ganti Rugi",
                    risk_rating="High",
                    summary="Batas tanggung jawab tidak seimbang dan merugikan Pihak Kedua.",
                    recommendation="Tambahkan batas maksimum ganti rugi sebesar nilai kontrak.",
                )
            ],
            medium_risk=[
                RiskGroupItem(
                    clause_ref="Pasal 10",
                    title="Pengakhiran Perjanjian",
                    risk_rating="Medium",
                    summary="Pihak Pertama dapat mengakhiri sepihak tanpa masa tenggang.",
                    recommendation="Tambahkan pemberitahuan tertulis 30 hari sebelumnya.",
                )
            ],
            low_risk=[
                RiskGroupItem(
                    clause_ref="Pasal 1",
                    title="Definisi",
                    risk_rating="Low",
                    summary="Definisi sudah sesuai standar.",
                    recommendation="",
                )
            ],
            missing_mandatory_clauses=[
                MissingClauseItem(
                    clause_name="Perlindungan Data Pribadi (UU PDP)",
                    importance="High",
                    reason="Belum mengatur kewajiban pemrosesan data pribadi sesuai UU 27/2022.",
                    suggested_text="Tambahkan klausul kepatuhan UU PDP.",
                )
            ],
        ),
    )


def test_detect_pemohon_first_vs_second_party():
    p_first = [
        PartySummary(party_name="PT Aplikanusa Lintasarta"),
        PartySummary(party_name="PT Mitra Teknologi"),
    ]
    assert detect_pemohon(p_first) == "Pihak Pertama (PT Aplikanusa Lintasarta)"

    p_second = [
        PartySummary(party_name="PT Dompet Nusantara Pay"),
        PartySummary(party_name="PT Aplikanusa Lintasarta"),
    ]
    assert detect_pemohon(p_second) == "Pihak Kedua (PT Aplikanusa Lintasarta)"

    p_other = [
        PartySummary(party_name="PT Alpha"),
        PartySummary(party_name="PT Beta"),
    ]
    assert detect_pemohon(p_other) == "Pihak Pertama (PT Alpha)"


def test_infer_doc_code_and_default_nomor():
    assert infer_doc_code("Perjanjian Kerja Sama (PKS)", "PKS_03.docx") == "PKS"
    assert infer_doc_code("Non-Disclosure Agreement", "nda.pdf") == "NDA"
    assert infer_doc_code("Nota Kesepahaman", "mou.docx") == "MOU"

    with patch("services.inspection_sheet_builder.pg_service.query_one", return_value={"cnt": 24}):
        nomor = generate_default_lp_nomor("Perjanjian Kerja Sama", "PKS_03.docx")
    assert re.match(r"^025/LA/PKS/24000/\d{4}$", nomor)


def test_build_payload_filters_only_risk_clauses():
    doc_row = {"id": "doc-1", "filename": "PKS_03.docx", "results_json": {}}
    lp = build_inspection_sheet_payload(
        doc_row=doc_row,
        summary_payload=_sample_summary_payload(),
        nomor_override="025B/LA/PKS/24000/2026",
        use_llm_condense=False,
    )
    assert lp.nomor == "025B/LA/PKS/24000/2026"
    assert lp.pemohon == "Pihak Kedua (PT Aplikanusa Lintasarta)"
    assert lp.tanggal == "5 November 2026"
    assert "PT Dompet Nusantara Pay" in lp.para_pihak
    # 1 High + 1 Medium + 1 Missing = 3 rows; Low ("Pasal 1") excluded
    assert len(lp.rows) == 3
    refs = [r.clause_ref for r in lp.rows]
    assert "Pasal 1" not in refs
    assert "Pasal 7" in refs
    assert "Pasal 10" in refs


def test_render_lp_docx_structure_and_blank_cells():
    doc_row = {"id": "doc-1", "filename": "PKS_03.docx", "results_json": {}}
    lp = build_inspection_sheet_payload(
        doc_row=doc_row,
        summary_payload=_sample_summary_payload(),
        nomor_override="025B/LA/PKS/24000/2026",
        use_llm_condense=False,
    )
    out_bytes = render_lp_docx(lp)
    out_doc = docx.Document(io.BytesIO(out_bytes))

    assert len(out_doc.tables) == 3
    t0 = out_doc.tables[0]
    # Persetujuan & Mengetahui remain blank
    assert t0.rows[1].cells[1].text.strip() == ""
    assert t0.rows[5].cells[1].text.strip() == ""
    # Metadata rows populated
    assert "Co-Branding" in t0.rows[6].cells[1].text
    assert "PT Aplikanusa Lintasarta" in t0.rows[7].cells[1].text
    assert t0.rows[8].cells[1].text.strip() == "025B/LA/PKS/24000/2026"
    assert t0.rows[9].cells[1].text.strip() == "5 November 2026"
    assert t0.rows[10].cells[1].text.strip() == "Pihak Kedua (PT Aplikanusa Lintasarta)"

    # Table 1: 1 header + 3 risk rows = 4 rows
    t1 = out_doc.tables[1]
    assert len(t1.rows) == 4
    assert t1.rows[0].cells[0].text.strip() == "Summary Perjanjian"
    assert "Pasal 7" in t1.rows[1].cells[0].text
    assert "[Risiko Tinggi]" in t1.rows[1].cells[1].text
    assert t1.rows[1].cells[2].text.strip() == ""
    assert t1.rows[1].cells[3].text.strip() == ""

    # Table 2 (sign-off) remains blank
    t2 = out_doc.tables[2]
    assert t2.rows[2].cells[1].text.strip() == ""


def test_render_lp_html_and_pdf_if_weasyprint_available():
    from services.inspection_sheet_pdf import render_lp_html, render_lp_pdf

    doc_row = {"id": "doc-1", "filename": "PKS_03.docx", "results_json": {}}
    lp = build_inspection_sheet_payload(
        doc_row=doc_row,
        summary_payload=_sample_summary_payload(),
        nomor_override="025B/LA/PKS/24000/2026",
        use_llm_condense=False,
    )
    html_str = render_lp_html(lp)
    assert "LEMBAR PEMERIKSAAN" in html_str
    assert "025B/LA/PKS/24000/2026" in html_str
    assert "Pihak Kedua (PT Aplikanusa Lintasarta)" in html_str
    assert "Pasal 7" in html_str
    try:
        pdf_bytes = render_lp_pdf(lp)
    except (ImportError, OSError) as e:
        pytest.skip(f"WeasyPrint unavailable on local host: {e}")
    assert pdf_bytes.startswith(b"%PDF-")


def test_router_prepare_and_export_docx():
    app = FastAPI()
    app.include_router(inspection_sheets.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "user-1", "username": "tester"}
    try:
        client = TestClient(app)
        sample_doc = {
            "id": "doc-1",
            "user_id": "user-1",
            "notebook_id": "ws-1",
            "filename": "PKS_03.docx",
            "company_name": "PT Aplikanusa Lintasarta",
            "results_json": json.dumps({"results": []}),
            "expiration_date": None,
        }
        summary_json = _sample_summary_payload().model_dump_json()

        with (
            patch("routers.inspection_sheets._verify_doc_access", return_value=sample_doc),
            patch(
                "routers.inspection_sheets.pg_service.query_one",
                return_value={"id": "sum-1", "status": "ready", "payload_json": summary_json},
            ),
            patch("routers.inspection_sheets.log_audit"),
        ):
            prep = client.post("/api/workspaces/ws-1/documents/doc-1/inspection-sheet/prepare", json={})
            assert prep.status_code == 200
            data = prep.json()
            assert data["status"] == "ready"
            assert data["pemohon"] == "Pihak Kedua (PT Aplikanusa Lintasarta)"
            assert data["risk_row_count"] == 3

            with patch("services.inspection_sheet_builder._condense_rows_indonesian", side_effect=lambda r: r):
                exp = client.post(
                    "/api/workspaces/ws-1/documents/doc-1/inspection-sheet/export",
                    json={"format": "docx", "nomor": "025B/LA/PKS/24000/2026"},
                )
            assert exp.status_code == 200
            assert "officedocument.wordprocessingml.document" in exp.headers["content-type"]
            assert "Lembar_Pemeriksaan.docx" in exp.headers["content-disposition"]
    finally:
        app.dependency_overrides.clear()
