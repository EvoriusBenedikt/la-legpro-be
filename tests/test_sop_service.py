"""Unit tests for SOP Studio service pipelines (Cases 8-12) using synthetic fixtures."""
from __future__ import annotations

import json

from services import sop_service


def test_sop_draft_structure_and_traceability(monkeypatch):
    fake_payload = {
        "title": "SOP Keamanan Informasi Perbankan",
        "document_number_placeholder": "[NOMOR_DOKUMEN]",
        "sections": {
            "tujuan": {"heading": "1. Tujuan", "content_markdown": "Melindungi data nasabah.", "regulation_refs": ["POJK Dummy 99/2025 Pasal 2"]},
            "ruang_lingkup": {"heading": "2. Ruang Lingkup", "content_markdown": "Seluruh sistem TI bank.", "regulation_refs": []},
            "definisi": {"heading": "3. Definisi", "content_markdown": "Insiden Siber adalah gangguan keamanan.", "regulation_refs": []},
            "ketentuan_umum": {"heading": "4. Ketentuan Umum", "content_markdown": "Wajib enkripsi AES-256.", "regulation_refs": ["POJK Dummy 99/2025 Pasal 5"]},
            "prosedur": {"heading": "5. Prosedur", "content_markdown": "1. Deteksi\n2. Eskalasi 1x24 jam.", "regulation_refs": []},
            "tanggung_jawab": {"heading": "6. Tanggung Jawab", "content_markdown": "CISO bertanggung jawab penuh.", "regulation_refs": []},
            "referensi": {"heading": "7. Referensi", "content_markdown": "POJK Dummy 99/2025 tentang Keamanan Informasi.", "regulation_refs": []},
        },
        "traceability_matrix": [
            {
                "obligation_id": "OBL-01",
                "regulation_source": "POJK Dummy 99/2025",
                "pasal_ayat": "Pasal 5 Ayat (1)",
                "obligation_summary": "Bank wajib menerapkan enkripsi data sensitif.",
                "sop_section": "Ketentuan Umum",
                "sop_clause_ref": "4.1",
            }
        ],
    }
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps(fake_payload))

    res = sop_service.generate_sop_draft(
        prompt="Susun SOP Keamanan Informasi",
        regulation_texts=[
            {"name": "POJK Dummy 99/2025", "text": "Pasal 5 Ayat (1): Bank wajib menerapkan enkripsi data sensitif."}
        ],
    )

    assert set(res["sections"].keys()) == {
        "tujuan", "ruang_lingkup", "definisi", "ketentuan_umum", "prosedur", "tanggung_jawab", "referensi"
    }
    assert res["missing_mandatory_sections"] == []
    assert res["traceability_matrix"][0]["source_verified"] is True
    assert res["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert res["auto_approved"] is False
    assert "STATUS: DRAFT — MEMERLUKAN PERSETUJUAN" in res["draft_html"]


def test_sop_revise_preserves_untouched_sections(monkeypatch):
    existing_sop = (
        "1. Tujuan\n"
        "SOP ini bertujuan menjaga ketersediaan sistem.\n\n"
        "2. Ruang Lingkup\n"
        "Berlaku bagi seluruh unit operasional TI.\n\n"
        "3. Backup Data\n"
        "Backup sistem dilakukan setiap 7 hari sekali.\n\n"
        "4. Kontrol Akses\n"
        "Akses admin menggunakan kata sandi tunggal.\n\n"
        "5. Penutup\n"
        "SOP ini berlaku sejak tanggal ditetapkan."
    )
    fake_payload = {
        "title": "Usulan Revisi SOP Keamanan TI",
        "regulatory_changes_summary": [
            {
                "old_provision": "Backup setiap 7 hari",
                "new_provision": "Backup harian + MFA wajib",
                "change_type": "Diperketat",
                "basis": "Pasal 12 Regulasi Baru",
            }
        ],
        "revisions": [
            {
                "section_id": "S3",
                "section_title": "3. Backup Data",
                "before_text": "3. Backup Data\nBackup sistem dilakukan setiap 7 hari sekali.",
                "after_text": "3. Backup Data\nBackup sistem wajib dilakukan setiap 1 hari (harian).",
                "change_reason": "Frekuensi backup diperketat menjadi harian.",
                "old_regulation_ref": "Regulasi Lama Pasal 4",
                "new_regulation_ref": "Regulasi Baru Pasal 12",
                "proposed_redaction": "3. Backup Data\nBackup sistem wajib dilakukan setiap 1 hari (harian).",
            },
            {
                "section_id": "S4",
                "section_title": "4. Kontrol Akses",
                "before_text": "4. Kontrol Akses\nAkses admin menggunakan kata sandi tunggal.",
                "after_text": "4. Kontrol Akses\nAkses admin wajib menggunakan Multi-Factor Authentication (MFA).",
                "change_reason": "Kewajiban MFA pada akses privileged.",
                "old_regulation_ref": "Regulasi Lama Pasal 6",
                "new_regulation_ref": "Regulasi Baru Pasal 14",
                "proposed_redaction": "4. Kontrol Akses\nAkses admin wajib menggunakan Multi-Factor Authentication (MFA).",
            },
        ],
    }
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps(fake_payload))

    res = sop_service.revise_sop_for_regulation_change(
        existing_sop_text=existing_sop,
        old_regulation_text="Pasal 4: Backup setiap 7 hari. Pasal 6: Kata sandi.",
        new_regulation_text="Pasal 12: Backup harian (1 hari). Pasal 14: MFA wajib.",
    )

    assert res["impacted_count"] == 2
    assert res["unchanged_count"] == 3
    unchanged_ids = [s["section_id"] for s in res["unchanged_sections"]]
    assert unchanged_ids == ["S1", "S2", "S5"]
    # Verbatim preservation check
    assert "SOP ini bertujuan menjaga ketersediaan sistem." in res["revised_full_markdown"]
    assert "Berlaku bagi seluruh unit operasional TI." in res["revised_full_markdown"]
    assert "SOP ini berlaku sejak tanggal ditetapkan." in res["revised_full_markdown"]
    assert res["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert res["auto_approved"] is False


def test_compliance_matrix_status_enum_and_evidence_guard(monkeypatch):
    fake_payload = {
        "title": "Matriks Kepatuhan POJK Dummy",
        "rows": [
            {
                "pasal_ketentuan": "Pasal 1",
                "kewajiban": "Enkripsi data nasabah",
                "dokumen_internal": "SOP Keamanan v1.0",
                "bagian_sop": "Bagian 2",
                "status": "Terpenuhi",
                "bukti_pendukung": "Seluruh data nasabah wajib dienkripsi menggunakan standar AES-256.",
                "gap": "-",
                "rekomendasi": "-",
            },
            {
                "pasal_ketentuan": "Pasal 2",
                "kewajiban": "Pelaporan insiden 24 jam",
                "dokumen_internal": "SOP Keamanan v1.0",
                "bagian_sop": "Bagian 5",
                "status": "Terpenuhi",
                "bukti_pendukung": "Klaim palsu yang tidak pernah ada di dalam teks SOP.",
                "gap": "-",
                "rekomendasi": "-",
            },
        ],
    }
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps(fake_payload))

    res = sop_service.build_compliance_mapping(
        regulation_text="Pasal 1: Enkripsi data. Pasal 2: Pelaporan insiden 24 jam.",
        internal_sops=[
            {
                "name": "SOP Keamanan v1.0",
                "text": "Bagian 2: Seluruh data nasabah wajib dienkripsi menggunakan standar AES-256.",
            }
        ],
    )

    assert len(res["rows"]) == 2
    # Row 0: grounded quote stays Terpenuhi
    assert res["rows"][0]["status"] == "Terpenuhi"
    assert res["rows"][0]["evidence_verified"] is True
    # Row 1: fabricated quote downgraded deterministically to Perlu Verifikasi
    assert res["rows"][1]["status"] == "Perlu Verifikasi"
    assert res["rows"][1]["evidence_verified"] is False
    assert "Verifikasi otomatis" in res["rows"][1]["gap"]
    assert res["summary"]["Terpenuhi"] == 1
    assert res["summary"]["Perlu Verifikasi"] == 1


def test_generate_sop_from_bank_template(monkeypatch):
    fake_payload = {
        "title": "SOP Manajemen Risiko TI",
        "document_number": "SOP-MR-001",
        "metadata_values": {"UNIT_KERJA": "Divisi Manajemen Risiko"},
        "sections_markdown": "## BAB I PENDAHULUAN\n\n### 1.1 Tujuan\nMengatur manajemen risiko TI.",
        "tables_included": True,
    }
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps(fake_payload))

    res = sop_service.generate_sop_from_bank_template(
        template_structure={
            "headings": [{"level": 1, "text": "BAB I PENDAHULUAN", "numbering_pattern": "BAB"}],
            "tables": [{"index": 0, "headers": ["Nomor"], "row_count": 2, "col_count": 2, "is_metadata_table": True}],
            "placeholders": ["[NOMOR_DOKUMEN]"],
            "outline_text": "- [BAB] BAB I PENDAHULUAN",
        },
        prompt="Susun SOP Manajemen Risiko TI",
    )

    assert res["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert res["auto_approved"] is False
    assert res["template_compliance"]["numbering_preserved"] is True
    assert res["template_compliance"]["draft_watermark_applied"] is True


def test_validate_draft_findings_and_no_auto_approval(monkeypatch):
    fake_payload = {
        "title": "Validasi Draft SOP Keamanan",
        "findings": [
            {
                "finding_id": "F-01",
                "category": "TANPA_DASAR_REGULASI",
                "severity": "Sedang",
                "draft_section": "Bagian 3",
                "draft_excerpt": "Denda internal Rp 500 ribu.",
                "source_reference": "-",
                "issue_description": "Tidak ada dasar regulasi.",
                "suggested_correction": "Hapus atau rujuk kebijakan SDM.",
            }
        ],
    }
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps(fake_payload))

    res = sop_service.validate_sop_draft(
        draft_text="Berdasarkan Pasal 99 POJK Dummy, denda internal Rp 500 ribu diterapkan.",
        source_regulations=[
            {"name": "POJK Dummy", "text": "Pasal 1: Ketentuan Umum. Pasal 2: Ruang Lingkup."}
        ],
    )

    assert "Pasal 99" in res["unmatched_citations"]
    categories = [f["category"] for f in res["findings"]]
    assert "TANPA_DASAR_REGULASI" in categories
    assert "SALAH_KUTIP" in categories
    assert res["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert res["auto_approved"] is False
    assert res["requires_human_signoff"] is True

    # Even with zero findings, must NEVER auto-approve
    monkeypatch.setattr(sop_service, "call_llm", lambda msgs, **kw: json.dumps({"findings": []}))
    clean_res = sop_service.validate_sop_draft(
        draft_text="Mengacu pada Pasal 1 POJK Dummy.",
        source_regulations=[{"name": "POJK Dummy", "text": "Pasal 1: Ketentuan Umum."}],
    )
    assert clean_res["summary"]["total_findings"] == 0
    assert clean_res["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert clean_res["auto_approved"] is False
    assert clean_res["requires_human_signoff"] is True
