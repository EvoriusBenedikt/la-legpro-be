"""Unit tests for Cases 13-16: policy conflict, duplication & scope disambiguation."""
import json
import os
import sys
from unittest.mock import patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services import policy_conflict_service  # noqa: E402


def test_case_13_explicit_parameter_conflict():
    docs = [
        {
            "doc_id": "doc_a",
            "title": "SOP Keamanan Akun",
            "provisions": [
                {"location": "Pasal 4", "text": "Password wajib diganti maksimal setiap 90 hari."}
            ],
        },
        {
            "doc_id": "doc_b",
            "title": "SOP Operasional TI",
            "provisions": [
                {"location": "Bab III.2", "text": "Password wajib diganti maksimal setiap 60 hari."}
            ],
        },
    ]

    mock_llm_json = json.dumps({
        "results": [
            {
                "pair_id": "doc_a::p1<>doc_b::p1",
                "classification": "explicit_conflict",
                "scope_a": {"subject": "user", "condition": "rotasi password", "exceptions": ""},
                "scope_b": {"subject": "user", "condition": "rotasi password", "exceptions": ""},
                "description": "Perbedaan batas maksimal penggantian password antara 90 hari dan 60 hari.",
                "parameter_diff": {
                    "parameter_name": "masa_berlaku_password",
                    "value_a": "90 hari",
                    "value_b": "60 hari",
                    "unit": "hari",
                },
                "harmonization_recommendation": "Selaraskan periode penggantian password menjadi satu standar tunggal.",
                # Simulate LLM trying to pick a winner; guardrail must strip it!
                "prevailing_document": "SOP Operasional TI",
                "requires_hierarchy_review": False,
                "hierarchy_guidance": "",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_llm_json):
        res = policy_conflict_service.analyze_policies(documents=docs)

    assert len(res["explicit_conflicts"]) == 1
    conflict = res["explicit_conflicts"][0]
    assert conflict["classification"] == "explicit_conflict"
    assert conflict["clause_a"]["location"] == "Pasal 4"
    assert conflict["clause_b"]["location"] == "Bab III.2"
    assert conflict["parameter_diff"]["value_a"] == "90 hari"
    assert conflict["parameter_diff"]["value_b"] == "60 hari"
    assert conflict["harmonization_recommendation"]
    # Guardrail assertions
    assert conflict["prevailing_document"] is None
    assert conflict["requires_hierarchy_review"] is True
    assert "hierarki" in conflict["hierarchy_guidance"].lower()


def test_case_14_semantic_conflict():
    docs = [
        {
            "doc_id": "kebijakan_data",
            "title": "Kebijakan Keamanan Data",
            "provisions": [
                {
                    "location": "Pasal 5",
                    "text": "Akses data nasabah hanya diberikan berdasarkan prinsip need to know.",
                }
            ],
        },
        {
            "doc_id": "sop_cabang",
            "title": "SOP Layanan Cabang",
            "provisions": [
                {
                    "location": "Pasal 8",
                    "text": "Seluruh pegawai dapat mengakses seluruh data nasabah tanpa pembatasan.",
                }
            ],
        },
    ]

    mock_llm_json = json.dumps({
        "results": [
            {
                "pair_id": "kebijakan_data::p1<>sop_cabang::p1",
                "classification": "semantic_conflict",
                "scope_a": {"subject": "pegawai", "condition": "akses data nasabah", "exceptions": ""},
                "scope_b": {"subject": "seluruh pegawai", "condition": "akses data nasabah", "exceptions": ""},
                "description": "Kebijakan Keamanan Data membatasi akses data nasabah (need to know), sedangkan SOP Layanan Cabang membuka akses tanpa pembatasan.",
                "security_or_compliance_impact": "Risiko kebocoran data nasabah dan pelanggaran prinsip least privilege serta regulasi PDP.",
                "harmonization_recommendation": "Revisi Pasal 8 SOP Layanan Cabang agar menerapkan pembatasan akses berbasis peran (need to know).",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_llm_json):
        res = policy_conflict_service.analyze_policies(documents=docs)

    assert len(res["semantic_conflicts"]) == 1
    sc = res["semantic_conflicts"][0]
    assert sc["classification"] == "semantic_conflict"
    assert sc["clause_a"]["document_title"] == "Kebijakan Keamanan Data"
    assert sc["clause_b"]["document_title"] == "SOP Layanan Cabang"
    assert sc["conflict_description"]
    assert "data nasabah" in sc["security_or_compliance_impact"].lower()


def test_case_15_duplication_identical_vs_substantive():
    # 1. Identical duplication
    identical_docs = [
        {
            "doc_id": "sop_1",
            "title": "SOP Kontrol Akses A",
            "provisions": [
                {
                    "location": "Pasal 3",
                    "text": "Setiap permintaan akses sistem produksi wajib mendapatkan persetujuan manajer unit dan pemilik sistem sebelum diaktifkan.",
                }
            ],
        },
        {
            "doc_id": "sop_2",
            "title": "SOP Kontrol Akses B",
            "provisions": [
                {
                    "location": "Bab II.1",
                    "text": "Setiap permintaan akses sistem produksi wajib mendapatkan persetujuan manajer unit dan pemilik sistem sebelum diaktifkan.",
                }
            ],
        },
    ]

    mock_ident = json.dumps({
        "results": [
            {
                "pair_id": "sop_1::p1<>sop_2::p1",
                "classification": "duplication_identical",
                "substance_summary": "Persetujuan ganda untuk akses sistem produksi.",
                "consolidation_recommendation": "Lakukan konsolidasi ke satu dokumen induk atau gunakan referensi silang.",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_ident):
        res_ident = policy_conflict_service.analyze_policies(documents=identical_docs)

    assert len(res_ident["duplications"]) == 1
    assert res_ident["duplications"][0]["duplication_kind"] == "identik"

    # 2. Substantive duplication (different wording, same substance)
    substantive_docs = [
        {
            "doc_id": "sop_infosec",
            "title": "SOP Pengamanan Informasi",
            "provisions": [
                {
                    "location": "Pasal 7",
                    "text": "Peninjauan hak akses pengguna terhadap aplikasi kritikal dilakukan berkala setiap enam bulan oleh pemilik aset.",
                }
            ],
        },
        {
            "doc_id": "sop_ops",
            "title": "SOP Operasional TI",
            "provisions": [
                {
                    "location": "Bab IV.3",
                    "text": "Owner sistem wajib mengevaluasi ulang daftar otorisasi akun user pada sistem inti sekurang-kurangnya dua kali dalam setahun.",
                }
            ],
        },
    ]

    mock_subst = json.dumps({
        "results": [
            {
                "pair_id": "sop_infosec::p1<>sop_ops::p1",
                "classification": "duplication_substantive",
                "substance_summary": "Kewajiban reviu berkala hak akses pengguna setiap 6 bulan / 2x setahun.",
                "consolidation_recommendation": "Konsolidasi aturan reviu hak akses ke SOP Pengamanan Informasi dan cantumkan referensi silang di SOP Operasional TI.",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_subst):
        # Use low threshold / direct mock pairing via embeddings to ensure pair is evaluated
        with patch.object(
            policy_conflict_service,
            "generate_candidate_pairs",
            return_value=[{
                "pair_id": "sop_infosec::p1<>sop_ops::p1",
                "provision_a": policy_conflict_service.segment_policy_provisions(substantive_docs[0])[0],
                "provision_b": policy_conflict_service.segment_policy_provisions(substantive_docs[1])[0],
                "cosine_similarity": 0.82,
                "lexical_similarity": 0.25,
                "token_overlap": 0.2,
                "has_param_diff": False,
                "has_opposing_polarity": False,
                "priority_score": 0.82,
            }],
        ):
            res_subst = policy_conflict_service.analyze_policies(documents=substantive_docs)

    assert len(res_subst["duplications"]) == 1
    dup = res_subst["duplications"][0]
    assert dup["duplication_kind"] == "substantif"
    assert dup["clause_a"]["document_title"] == "SOP Pengamanan Informasi"
    assert dup["clause_b"]["document_title"] == "SOP Operasional TI"
    assert "konsolidasi" in dup["consolidation_recommendation"].lower() or "referensi silang" in dup["consolidation_recommendation"].lower()


def test_case_16_false_positive_suppression_and_needs_verification():
    # Fixture A: Disjoint scope + explicit exception (human user vs service account vault)
    disjoint_docs = [
        {
            "doc_id": "sop_user",
            "title": "SOP Keamanan Akun",
            "provisions": [
                {"location": "Pasal 4", "text": "Password user manusia wajib diganti setiap 90 hari."}
            ],
        },
        {
            "doc_id": "sop_vault",
            "title": "SOP Integrasi Database",
            "provisions": [
                {
                    "location": "Pasal 9",
                    "text": "Credential akun layanan aplikasi ke database dikecualikan dari rotasi 90 hari dan dirotasi otomatis melalui vault setiap 180 hari.",
                }
            ],
        },
    ]

    mock_disjoint = json.dumps({
        "results": [
            {
                "pair_id": "sop_user::p1<>sop_vault::p1",
                "classification": "not_conflict_different_scope",
                "scope_a": {"subject": "user manusia", "condition": "rotasi manual", "exceptions": ""},
                "scope_b": {"subject": "akun layanan aplikasi ke database", "condition": "rotasi otomatis via vault", "exceptions": "dikecualikan dari rotasi 90 hari"},
                "scope_difference_reason": "Subjek berbeda (user manusia vs service account aplikasi ke database) dan terdapat pengecualian eksplisit.",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_disjoint):
        res_disjoint = policy_conflict_service.analyze_policies(documents=disjoint_docs)

    assert len(res_disjoint["explicit_conflicts"]) == 0
    assert len(res_disjoint["semantic_conflicts"]) == 0
    assert len(res_disjoint["suppressed_false_positives"]) == 1
    assert "pengecualian" in res_disjoint["suppressed_false_positives"][0]["scope_difference_reason"].lower()

    # Fixture B: Ambiguous scope -> needs_verification
    ambiguous_docs = [
        {
            "doc_id": "sop_a",
            "title": "SOP Akun Umum",
            "provisions": [
                {"location": "Pasal 2", "text": "Password wajib diganti setiap 90 hari."}
            ],
        },
        {
            "doc_id": "sop_b",
            "title": "SOP Akun Khusus",
            "provisions": [
                {"location": "Pasal 6", "text": "Akun khusus tertentu dapat menggunakan masa berlaku password 180 hari."}
            ],
        },
    ]

    mock_ambig = json.dumps({
        "results": [
            {
                "pair_id": "sop_a::p1<>sop_b::p1",
                "classification": "needs_verification",
                "description": "SOP Akun Khusus tidak mendefinisikan secara tegas kategori 'akun khusus tertentu'.",
                "verification_question": "Apakah 'akun khusus tertentu' merujuk pada service account atau akun user manusia tertentu?",
            }
        ]
    })

    with patch.object(policy_conflict_service.embed_service, "embed_documents", side_effect=RuntimeError("offline")), \
         patch.object(policy_conflict_service, "call_llm", return_value=mock_ambig):
        res_ambig = policy_conflict_service.analyze_policies(documents=ambiguous_docs)

    assert len(res_ambig["needs_verification"]) == 1
    nv = res_ambig["needs_verification"][0]
    assert nv["status"] == "perlu_verifikasi"
    assert nv["verification_question"]
