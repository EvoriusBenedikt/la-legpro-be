"""Unit tests for Case 17: corpus-wide regulatory change impact analysis."""
import json
import os
import sys
from unittest.mock import patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services import policy_impact_service  # noqa: E402


_SYNTHETIC_INTERNAL_DOCS = [
    {
        "doc_id": "sop_infosec",
        "title": "SOP Pengamanan Informasi",
        "chunks": [
            {
                "location": "Bab IV Pasal 10",
                "text": "Klasifikasi dan inventarisasi aset informasi dilakukan secara berkala 2 kali dalam 3 tahun oleh pemilik aset.",
            }
        ],
    },
    {
        "doc_id": "sop_ops_ti",
        "title": "SOP Operasional TI",
        "chunks": [
            {
                "location": "Bab V.2",
                "text": "Serah terima aset informasi dan proses decommissioning perangkat keras wajib dicatat dalam berita acara operasional TI.",
            }
        ],
    },
    {
        "doc_id": "sop_vendor",
        "title": "SOP Pengadaan Vendor",
        "chunks": [
            {
                "location": "Pasal 14",
                "text": "Vendor pihak ketiga yang menangani pemusnahan atau disposal perangkat keras harus menandatangani berita acara serah terima.",
            }
        ],
    },
    {
        "doc_id": "sop_hr_cuti",
        "title": "SOP Cuti & Lembur Karyawan",
        "chunks": [
            {
                "location": "Pasal 3",
                "text": "Pengajuan cuti tahunan dan lembur karyawan wajib disetujui oleh atasan langsung minimal 3 hari kerja sebelumnya.",
            }
        ],
    },
]


def test_case_17_regulatory_impact_analysis():
    obligations_resp = json.dumps({
        "obligations": [
            {
                "obligation_id": "OBL-1",
                "topic": "Inventarisasi dan Klasifikasi Aset Informasi",
                "requirement": "Klasifikasi dan inventarisasi aset informasi wajib dilakukan berkala minimal 1 kali setahun disertai penghapusan aman (secure disposal).",
                "keywords": ["aset", "informasi", "klasifikasi", "inventarisasi", "disposal", "decommissioning", "perangkat"],
                "regulatory_basis": "POJK Pengelolaan Aset Informasi 2026, Pasal 12",
            }
        ]
    })

    def fake_call_llm(messages, **kwargs):
        user_msg = messages[-1]["content"]
        if "Teks Regulasi:" in user_msg:
            return obligations_resp
        if "SOP Pengamanan Informasi" in user_msg:
            return json.dumps({
                "impacted": True,
                "impact_type": "direct",
                "internal_section": "Bab IV Pasal 10",
                "current_condition": "Inventarisasi aset informasi saat ini dilakukan 2 kali dalam 3 tahun.",
                "evidence_excerpt": "Klasifikasi dan inventarisasi aset informasi dilakukan secara berkala 2 kali dalam 3 tahun oleh pemilik aset.",
                "required_changes": "Ubah frekuensi klasifikasi dan inventarisasi aset informasi menjadi minimal 1 kali setiap tahun.",
                "revision_priority": "tinggi",
                "priority_rationale": "Ketentuan frekuensi saat ini tidak memenuhi batas minimal tahunan pada POJK.",
                "regulatory_basis": "POJK Pengelolaan Aset Informasi 2026, Pasal 12",
            })
        if "SOP Operasional TI" in user_msg:
            return json.dumps({
                "impacted": True,
                "impact_type": "indirect",
                "internal_section": "Bab V.2",
                "current_condition": "Decommissioning perangkat hanya dicatat dalam berita acara tanpa standar secure disposal.",
                "evidence_excerpt": "Serah terima aset informasi dan proses decommissioning perangkat keras wajib dicatat dalam berita acara operasional TI.",
                "required_changes": "Tambahkan prosedur penghapusan aman (secure disposal) pada tahap decommissioning.",
                "revision_priority": "sedang",
                "priority_rationale": "Terkait proses decommissioning aset informasi.",
                "regulatory_basis": "POJK Pengelolaan Aset Informasi 2026, Pasal 12",
            })
        if "SOP Pengadaan Vendor" in user_msg:
            return json.dumps({
                "impacted": True,
                "impact_type": "indirect",
                "internal_section": "Pasal 14",
                "current_condition": "Vendor disposal perangkat keras hanya disyaratkan berita acara serah terima.",
                "evidence_excerpt": "Vendor pihak ketiga yang menangani pemusnahan atau disposal perangkat keras harus menandatangani berita acara serah terima.",
                "required_changes": "Sertakan klausul sertifikasi penghapusan aman (secure disposal) pada kontrak vendor.",
                "revision_priority": "rendah",
                "priority_rationale": "Penyesuaian administratif kontrak vendor pihak ketiga.",
                "regulatory_basis": "POJK Pengelolaan Aset Informasi 2026, Pasal 12",
            })
        return json.dumps({"impacted": False})

    with patch.object(policy_impact_service, "call_llm", side_effect=fake_call_llm):
        res = policy_impact_service.run_impact_analysis(
            prompt_query="Identifikasi semua SOP yang terdampak oleh perubahan pengaturan pengelolaan aset informasi.",
            regulation_title="POJK Pengelolaan Aset Informasi 2026",
            regulation_text="Pasal 12: Klasifikasi dan inventarisasi aset informasi berkala minimal 1x setahun serta penghapusan aman.",
            internal_docs=_SYNTHETIC_INTERNAL_DOCS,
        )

    impacted_by_title = {d["document_title"]: d for d in res["impacted_documents"]}
    unaffected_titles = {d["document_title"] for d in res["unaffected_documents"]}

    assert "SOP Pengamanan Informasi" in impacted_by_title
    assert impacted_by_title["SOP Pengamanan Informasi"]["impact_type"] == "direct"
    assert impacted_by_title["SOP Pengamanan Informasi"]["revision_priority"] == "tinggi"

    assert "SOP Operasional TI" in impacted_by_title
    assert impacted_by_title["SOP Operasional TI"]["impact_type"] == "indirect"
    assert impacted_by_title["SOP Operasional TI"]["revision_priority"] in ("sedang", "rendah")

    assert "SOP Pengadaan Vendor" in impacted_by_title
    assert impacted_by_title["SOP Pengadaan Vendor"]["internal_section"] == "Pasal 14"

    assert "SOP Cuti & Lembur Karyawan" not in impacted_by_title
    assert "SOP Cuti & Lembur Karyawan" in unaffected_titles
    assert res["dropped_unverified_count"] == 0


def test_case_17_anti_hallucination_guardrail():
    candidates = {
        "sop_infosec": {
            "document_title": "SOP Pengamanan Informasi",
            "source_ref": "sop_infosec",
            "chunks": [
                {
                    "document_title": "SOP Pengamanan Informasi",
                    "source_ref": "sop_infosec",
                    "location": "Pasal 10",
                    "text": "Klasifikasi dan inventarisasi aset informasi dilakukan secara berkala 2 kali dalam 3 tahun.",
                }
            ],
        }
    }

    fabricated_assessments = [
        {
            "document_title": "SOP Pengamanan Informasi",
            "source_ref": "sop_infosec",
            "impact_type": "direct",
            "internal_section": "Pasal 10",
            "current_condition": "Dilakukan 2x dalam 3 tahun.",
            "evidence_excerpt": "Klasifikasi dan inventarisasi aset informasi dilakukan secara berkala 2 kali dalam 3 tahun.",
            "required_changes": "Ubah menjadi 1x setahun.",
            "revision_priority": "tinggi",
            "priority_rationale": "Wajib tahunan.",
            "regulatory_basis": "POJK 2026 Pasal 12",
        },
        {
            "document_title": "SOP Cuti & Lembur Karyawan",
            "source_ref": "sop_hr_cuti",
            "impact_type": "direct",
            "internal_section": "Pasal 99",
            "current_condition": "Mengatur klasifikasi aset cuti.",
            "evidence_excerpt": "Karyawan wajib melaporkan klasifikasi server rahasia sebelum cuti tahunan.",
            "required_changes": "Revisi total.",
            "revision_priority": "tinggi",
            "priority_rationale": "Halusinasi.",
            "regulatory_basis": "POJK 2026 Pasal 12",
        },
    ]

    verified, dropped = policy_impact_service.verify_impact_evidence(fabricated_assessments, candidates)
    assert len(verified) == 1
    assert verified[0]["document_title"] == "SOP Pengamanan Informasi"
    assert dropped == 1
