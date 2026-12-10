"""Unit and router tests for Lembar Pemeriksaan (Inspection Sheet)."""
from __future__ import annotations

import io
import json
import re
from unittest.mock import patch

import docx
from docx.oxml.ns import qn
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import auth
from models.inspection_sheet import (
    DEFAULT_APPROVAL_STATUS,
    DEFAULT_PEMOHON_PLACEHOLDER,
    CatatanLegalItem,
    InspectionSheetMetadata,
    InspectionSheetParty,
    StructuredInspectionSheetLLMOutput,
    SummaryPerjanjianItem,
)
from models.summary_report import (
    DocumentOverview,
    MissingClauseItem,
    PartySummary,
    RiskGroupItem,
    RiskSummary,
    SummaryReportPayload,
)
from routers import inspection_sheets
from services.inspection_sheet_builder import (
    build_inspection_sheet_payload,
    build_lp_system_prompt,
    detect_client_context,
    detect_pemohon,
    format_para_pihak,
    generate_default_lp_nomor,
    infer_doc_code,
    normalize_pemohon_divisi,
    postprocess_structured_lp,
)
from services.inspection_sheet_docx import render_lp_docx
from services.signature_scanner import SignatureScanResult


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


def test_detect_client_context_and_pemohon_fallback():
    p_first = [
        PartySummary(party_name="PT Aplikanusa Lintasarta"),
        PartySummary(party_name="PT Mitra Teknologi"),
    ]
    assert detect_client_context(p_first) == ("PT Aplikanusa Lintasarta", "Pihak Pertama")

    p_second = [
        PartySummary(party_name="PT Dompet Nusantara Pay"),
        PartySummary(party_name="PT Aplikanusa Lintasarta"),
    ]
    assert detect_client_context(p_second) == ("PT Aplikanusa Lintasarta", "Pihak Kedua")

    # Pemohon never falls back to company legal name; uses placeholder unless division is explicit
    assert detect_pemohon(p_first) == DEFAULT_PEMOHON_PLACEHOLDER
    assert normalize_pemohon_divisi("PT Aplikanusa Lintasarta") == DEFAULT_PEMOHON_PLACEHOLDER
    assert normalize_pemohon_divisi("Pihak Pertama") == DEFAULT_PEMOHON_PLACEHOLDER
    assert normalize_pemohon_divisi("Divisi Enterprise Solution") == "Divisi Enterprise Solution"


def test_system_prompt_injects_client_variables():
    prompt = build_lp_system_prompt("PT Aplikanusa Lintasarta", "Pihak Kedua")
    assert 'PT Aplikanusa Lintasarta ("Pihak Kedua")' in prompt
    assert "DILARANG merekomendasikan pembatasan hak komersial PT Aplikanusa Lintasarta" in prompt
    assert "RUBRIK TINGKAT RISIKO" in prompt
    assert "WAJIB SITASI REGULASI LENGKAP" in prompt
    assert "DILARANG keras menuliskan sitasi yang terpotong" in prompt


def test_para_pihak_alias_formatting():
    formatted = format_para_pihak(
        [
            InspectionSheetParty(
                nama_resmi="PT Dompet Nusantara Pay",
                alias=["DanaNusa"],
                peran="Pihak Pertama",
            ),
            InspectionSheetParty(
                nama_resmi="PT Aplikanusa Lintasarta",
                alias=[],
                peran="Pihak Kedua",
            ),
        ]
    )
    assert '- PT Dompet Nusantara Pay ("DanaNusa" / "Pihak Pertama")' in formatted
    assert '- PT Aplikanusa Lintasarta ("Pihak Kedua")' in formatted


def test_postprocess_deduplicates_signature_and_groups_notes():
    raw = StructuredInspectionSheetLLMOutput(
        metadata=InspectionSheetMetadata(
            perihal="PERJANJIAN KERJA SAMA",
            para_pihak=[
                InspectionSheetParty(nama_resmi="PT Mitra", alias=["MITRA"], peran="Pihak Kedua"),
            ],
            pemohon_divisi="PT Aplikanusa Lintasarta",  # must be normalized to placeholder
            status_tanda_tangan="Belum Ditandatangani",
        ),
        konfirmasi_user="Mohon konfirmasi ruang lingkup.\nStatus Tanda Tangan: Belum Ditandatangani",
        summary_perjanjian=[
            SummaryPerjanjianItem(
                id=1,
                referensi="Pasal 6",
                topik="Jangka Waktu",
                ringkasan_substantif="Berlaku 3 tahun dengan perpanjangan otomatis.",
            ),
            SummaryPerjanjianItem(
                id=2,
                referensi="Pasal 12",
                topik="Hukum yang Berlaku",
                ringkasan_substantif="Tunduk pada hukum RI dengan arbitrase BANI.",
            ),
        ],
        catatan_legal=[
            CatatanLegalItem(
                id=1,
                referensi="Pasal 6",
                related_summary_id=1,
                risk_level="Menengah",
                celah_atau_risiko="• Perpanjangan otomatis tanpa persetujuan tertulis.",
                rekomendasi_konkret="- Ubah menjadi perpanjangan berdasarkan kesepakatan tertulis.",
            ),
            CatatanLegalItem(
                id=2,
                referensi="Klausul Tidak Ditemukan",
                related_summary_id=None,
                risk_level="Rendah",
                celah_atau_risiko="Batas notifikasi force majeure belum dibatasi 7 hari.",
                rekomendasi_konkret="Tambahkan batas notifikasi tertulis 7 hari kalender.",
            ),
            CatatanLegalItem(
                id=3,
                referensi="Klausul Tidak Ditemukan",
                related_summary_id=None,
                risk_level="Tinggi",
                celah_atau_risiko="Tidak ada klausul pelindungan data pribadi (UU PDP).\nStatus Tanda Tangan: Belum Ditandatangani",
                rekomendasi_konkret="Tambahkan klausul kepatuhan UU PDP & indemnity kebocoran data.",
            ),
        ],
    )
    cleaned, rows = postprocess_structured_lp(raw)
    assert cleaned.metadata.pemohon_divisi == DEFAULT_PEMOHON_PLACEHOLDER
    assert "tanda tangan" not in cleaned.konfirmasi_user.lower()
    # 2 summary rows + 1 missing-clauses row
    assert len(rows) == 3
    assert rows[0].notes[0].risk_level == "Menengah"
    assert not rows[0].notes[0].celah_atau_risiko.startswith("•")
    assert rows[1].catatan_legal == "Tidak ada catatan khusus."
    # Missing clauses row sorted Tinggi -> Rendah, and signature status stripped
    assert rows[2].is_missing_clauses_row is True
    assert [n.risk_level for n in rows[2].notes] == ["Tinggi", "Rendah"]
    assert "tanda tangan" not in rows[2].catatan_legal.lower()


def test_infer_doc_code_and_default_nomor():
    assert infer_doc_code("Perjanjian Kerja Sama (PKS)", "PKS_03.docx") == "PKS"
    assert infer_doc_code("Non-Disclosure Agreement", "nda.pdf") == "NDA"
    assert infer_doc_code("Nota Kesepahaman", "mou.docx") == "MOU"

    with patch("services.inspection_sheet_builder.pg_service.query_one", return_value={"cnt": 24}):
        nomor = generate_default_lp_nomor("Perjanjian Kerja Sama", "PKS_03.docx")
    assert re.match(r"^025/LA/PKS/24000/\d{4}$", nomor)


def test_build_payload_deterministic_and_signature_once():
    doc_row = {"id": "doc-1", "filename": "PKS_03.docx", "results_json": {}}
    sig = SignatureScanResult(status="Belum Ditandatangani", detail="Tidak ditemukan tanda tangan")
    with patch("services.inspection_sheet_builder.scan_document_signatures", return_value=sig):
        lp = build_inspection_sheet_payload(
            doc_row=doc_row,
            summary_payload=_sample_summary_payload(),
            nomor_override="025B/LA/PKS/24000/2026",
            use_llm_condense=False,
        )
    assert lp.nomor == "025B/LA/PKS/24000/2026"
    assert lp.pemohon == f"Divisi/Bagian: {DEFAULT_PEMOHON_PLACEHOLDER}"
    assert lp.tanggal == "5 November 2026"
    assert 'PT Dompet Nusantara Pay ("DanaNusa" / "Pihak Pertama")' in lp.para_pihak
    assert DEFAULT_APPROVAL_STATUS in lp.keterangan
    assert "Status Tanda Tangan: Belum Ditandatangani" in lp.keterangan
    # 2 summary rows (Pasal 7, Pasal 10) + 1 missing clauses row (UU PDP) = 3 rows
    assert len(lp.rows) == 3
    for row in lp.rows:
        assert "tanda tangan" not in row.catatan_legal.lower()


def test_render_lp_docx_structure_pagination_and_bullets():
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
    assert t0.rows[1].cells[1].text.strip() == ""
    assert t0.rows[5].cells[1].text.strip() == ""
    assert "CO-BRANDING" in t0.rows[6].cells[1].text
    assert "PT Aplikanusa Lintasarta" in t0.rows[7].cells[1].text
    assert t0.rows[8].cells[1].text.strip() == "025B/LA/PKS/24000/2026"
    assert t0.rows[9].cells[1].text.strip() == "5 November 2026"
    assert t0.rows[10].cells[1].text.strip() == f"Divisi/Bagian: {DEFAULT_PEMOHON_PLACEHOLDER}"

    # Table 1: 1 header (with tblHeader) + 3 data rows (1 per item) + 1 Catatan Tambahan row = 5 rows, 5 cols
    t1 = out_doc.tables[1]
    assert len(t1.rows) == 5
    assert len(t1.rows[0].cells) == 5
    assert t1.rows[0]._tr.get_or_add_trPr().find(qn("w:tblHeader")) is not None
    assert [c.text.strip() for c in t1.rows[0].cells] == [
        "No.",
        "Pasal",
        "Catatan Legal",
        "Keterangan User",
        "Paraf User",
    ]
    assert t1.rows[1].cells[0].text.strip() == "1."
    assert "Pasal 7" in t1.rows[1].cells[1].text
    assert "[Risiko Tinggi]" in t1.rows[1].cells[2].text
    assert t1.rows[1].cells[3].text.strip() == ""
    assert t1.rows[1].cells[4].text.strip() == ""
    assert t1.rows[2].cells[0].text.strip() == "2."
    assert "Pasal 10" in t1.rows[2].cells[1].text
    assert t1.rows[3].cells[0].text.strip() == "3."
    assert "Klausul Penting yang Belum Diatur dalam Draf" in t1.rows[3].cells[1].text
    assert "Catatan Tambahan (Jika ada):" in t1.rows[4].cells[0].text

    # Table 2 (sign-off): cantSplit on every row, remains blank
    t2 = out_doc.tables[2]
    for s_row in t2.rows:
        assert s_row._tr.get_or_add_trPr().find(qn("w:cantSplit")) is not None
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
    assert "display: table-header-group;" in html_str
    assert "risk-tinggi" in html_str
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
            patch("services.inspection_sheet_builder._generate_structured_lp_with_llm", return_value=None),
        ):
            prep = client.post("/api/workspaces/ws-1/documents/doc-1/inspection-sheet/prepare", json={})
            assert prep.status_code == 200
            data = prep.json()
            assert data["status"] == "ready"
            assert data["pemohon"] == f"Divisi/Bagian: {DEFAULT_PEMOHON_PLACEHOLDER}"
            assert data["risk_row_count"] == 3

            exp = client.post(
                "/api/workspaces/ws-1/documents/doc-1/inspection-sheet/export",
                json={"format": "docx", "nomor": "025B/LA/PKS/24000/2026"},
            )
            assert exp.status_code == 200
            assert "officedocument.wordprocessingml.document" in exp.headers["content-type"]
            assert "Lembar_Pemeriksaan.docx" in exp.headers["content-disposition"]
    finally:
        app.dependency_overrides.clear()


def test_router_save_and_export_edited_lp():
    app = FastAPI()
    app.include_router(inspection_sheets.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "user-1", "username": "tester"}
    saved_store: dict[str, str] = {}

    def fake_execute(sql, params=None):
        if "SET lp_payload_json" in sql and params:
            saved_store["lp_payload_json"] = params[0]

    def fake_query_one(sql, params=None):
        return {
            "id": "sum-1",
            "status": "ready",
            "payload_json": _sample_summary_payload().model_dump_json(),
            "lp_payload_json": saved_store.get("lp_payload_json"),
        }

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
        with (
            patch("routers.inspection_sheets._verify_doc_access", return_value=sample_doc),
            patch("routers.inspection_sheets.pg_service.query_one", side_effect=fake_query_one),
            patch("routers.inspection_sheets.pg_service.execute", side_effect=fake_execute),
            patch("routers.inspection_sheets.log_audit"),
        ):
            save_res = client.put(
                "/api/workspaces/ws-1/documents/doc-1/inspection-sheet",
                json={
                    "perihal": "ADDENDUM NO. 1",
                    "para_pihak": "PT Mitra (\"Mitra\")",
                    "nomor": "099/LA/ADD/24000/2026",
                    "tanggal": "10 Desember 2026",
                    "pemohon": "Divisi/Bagian: Supply Chain Management",
                    "keterangan": "- Perpanjangan layanan 5 tahun.",
                    "persetujuan": [{"kepada": "Hariyadi", "tanggal": "10 Des", "paraf": "HY"}],
                    "mengetahui": {"kepada": "Billy Nikolas S", "tanggal": "", "paraf": "BNS"},
                    "rows": [
                        {
                            "clause_ref": "Pasal 2",
                            "risk_rating": "Menengah",
                            "summary_perjanjian": "Jangka waktu 5 tahun",
                            "catatan_legal": "Mohon dipastikan sudah sesuai kebutuhan.",
                            "notes": [],
                            "is_missing_clauses_row": False,
                            "keterangan_user": "Sudah sesuai",
                            "paraf_user": "SCM",
                        }
                    ],
                    "catatan_tambahan": "Prioritaskan minggu ini.",
                    "signoff": {
                        "manager": {"tanggal": "", "paraf": "MEL"},
                        "pembuat": {"tanggal": "10 Des 2026", "paraf": "BIN"},
                    },
                },
            )
            assert save_res.status_code == 200
            assert save_res.json()["is_edited"] is True

            prep = client.post("/api/workspaces/ws-1/documents/doc-1/inspection-sheet/prepare", json={})
            assert prep.status_code == 200
            pdata = prep.json()
            assert pdata["is_edited"] is True
            assert pdata["persetujuan"][0]["kepada"] == "Hariyadi"
            assert pdata["catatan_tambahan"] == "Prioritaskan minggu ini."

            exp = client.post(
                "/api/workspaces/ws-1/documents/doc-1/inspection-sheet/export",
                json={"format": "docx"},
            )
            assert exp.status_code == 200
            out_doc = docx.Document(io.BytesIO(exp.content))
            assert out_doc.tables[0].rows[1].cells[1].text.strip() == "Hariyadi"
            assert out_doc.tables[0].rows[5].cells[1].text.strip() == "Billy Nikolas S"
            assert out_doc.tables[1].rows[1].cells[3].text.strip() == "Sudah sesuai"
            assert out_doc.tables[1].rows[1].cells[4].text.strip() == "SCM"
            assert "Prioritaskan minggu ini." in out_doc.tables[1].rows[2].cells[0].text
            assert out_doc.tables[2].rows[2].cells[2].text.strip() == "MEL"
            assert out_doc.tables[2].rows[2].cells[4].text.strip() == "BIN"
    finally:
        app.dependency_overrides.clear()


def test_render_paraf_png_image_in_docx_and_html():
    from models.inspection_sheet import ApprovalEntry, InspectionSheetPayload, InspectionSheetRow, SignoffBlock, SignoffParty
    from services.inspection_sheet_pdf import render_lp_html

    # 1x1 transparent PNG data URI
    tiny_png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
    )
    payload = InspectionSheetPayload(
        perihal="PERJANJIAN UJI",
        para_pihak="PT Mitra",
        nomor="001/LA/PKS/24000/2026",
        tanggal="10 Desember 2026",
        pemohon="Divisi/Bagian: Legal",
        keterangan="- Ringkasan uji.",
        persetujuan=[ApprovalEntry(kepada="Hariyadi", tanggal="10 Des", paraf=tiny_png)],
        rows=[
            InspectionSheetRow(
                clause_ref="Pasal 1",
                risk_rating="Rendah",
                summary_perjanjian="Definisi",
                catatan_legal="Sesuai.",
                paraf_user=tiny_png,
            )
        ],
        signoff=SignoffBlock(
            manager=SignoffParty(tanggal="", paraf=tiny_png),
            pembuat=SignoffParty(tanggal="10 Des", paraf="BIN"),
        ),
    )
    out_doc = docx.Document(io.BytesIO(render_lp_docx(payload)))
    assert len(out_doc.inline_shapes) == 3

    html_str = render_lp_html(payload)
    assert '<img src="data:image/png;base64,' in html_str
