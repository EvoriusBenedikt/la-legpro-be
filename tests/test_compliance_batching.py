"""Unit tests for compliance pipeline optimizations:
1. CrossEncoder reranking replacing per-clause LLM filtering
2. Batched clause verification with per-clause fallback
"""
import json
from unittest.mock import patch

from routers import compliance


class _FakeReranker:
    def __init__(self, scores):
        self._scores = scores
        self.calls = []

    def predict(self, pairs):
        self.calls.append(pairs)
        return self._scores


def _make_cand(idx: int, dist: float, text: str = "Regulasi teks"):
    return {
        "row": {"dist": dist, "id": f"c{idx}"},
        "text": f"{text} {idx}",
        "reg_name": f"UU Nomor {idx}",
    }


def _make_ctx(idx: int):
    return {
        "pasal_label": f"Pasal {idx}",
        "desc": f"Isi klausul kontrak nomor {idx} mengenai kewajiban para pihak.",
        "supporting_regulations": [{"regulation_id": idx, "jenis": "UU", "nomor": str(idx)}],
        "relevant_refs": [f"--- UU Nomor {idx} (berlaku) ---\nKetentuan regulasi {idx}"],
    }


def test_rerank_candidate_regulations_sorts_and_filters_by_score():
    cands = [_make_cand(0, 0.35), _make_cand(1, 0.40), _make_cand(2, 0.31)]
    fake = _FakeReranker([-0.5, -5.0, 2.3])

    with patch("services.rag_service.get_reranker", return_value=fake):
        kept = compliance._rerank_candidate_regulations("Klausul pembayaran", cands, min_score=-2.0)

    assert [c["reg_name"] for c in kept] == ["UU Nomor 2", "UU Nomor 0"]
    assert len(fake.calls) == 1
    assert len(fake.calls[0]) == 3


def test_rerank_candidate_regulations_falls_back_on_error():
    cands = [_make_cand(0, 0.42), _make_cand(1, 0.29), _make_cand(2, 0.35), _make_cand(3, 0.31)]

    with patch("services.rag_service.get_reranker", side_effect=RuntimeError("no model")):
        kept = compliance._rerank_candidate_regulations("Klausul pembayaran", cands)

    assert [c["reg_name"] for c in kept] == ["UU Nomor 1", "UU Nomor 3", "UU Nomor 2"]


def test_verify_clauses_batch_parses_results_in_order():
    ctxs = [_make_ctx(1), _make_ctx(2), _make_ctx(3)]
    payload = {
        "results": [
            {
                "id": 2,
                "status": "FATAL",
                "pasal_regulasi_terkait": "Pasal 3 UU 3",
                "penjelasan": "Melanggar ketentuan 3.",
                "rekomendasi": "Ubah klausul 3.",
                "ai_analysis": "Risiko tinggi.",
                "posisi_perusahaan": "MERUGIKAN",
                "catatan_posisi": "Berat sebelah.",
            },
            {
                "id": 0,
                "status": "SESUAI",
                "pasal_regulasi_terkait": "Pasal 1 UU 1",
                "penjelasan": "Patuh.",
                "rekomendasi": "",
                "ai_analysis": "",
                "posisi_perusahaan": "NETRAL",
                "catatan_posisi": "Seimbang.",
            },
            {
                "id": 1,
                "status": "BERESIKO",
                "pasal_regulasi_terkait": "Pasal 2 UU 2",
                "penjelasan": "Perlu klarifikasi.",
                "rekomendasi": "Perjelas.",
                "ai_analysis": "Menengah.",
                "posisi_perusahaan": "MENGUNTUNGKAN",
                "catatan_posisi": "Melindungi kita.",
            },
        ]
    }

    with patch.object(compliance, "call_llm", return_value=json.dumps(payload)) as mock_llm:
        results = compliance.verify_clauses_batch(
            ctxs, "PKS", "PT A", "PT B", "Keuangan", "Kerja Sama", "PT A", "Penyedia"
        )

    assert mock_llm.call_count == 1
    assert [r["pasal"] for r in results] == ["Pasal 1", "Pasal 2", "Pasal 3"]
    assert [r["status"] for r in results] == ["SESUAI", "BERESIKO", "FATAL"]
    assert [r["posisi_perusahaan"] for r in results] == ["NETRAL", "MENGUNTUNGKAN", "MERUGIKAN"]


def test_verify_clauses_batch_falls_back_for_missing_items():
    ctxs = [_make_ctx(1), _make_ctx(2)]
    partial_payload = {
        "results": [
            {
                "id": 0,
                "status": "SESUAI",
                "pasal_regulasi_terkait": "Pasal 1 UU 1",
                "penjelasan": "Patuh.",
                "rekomendasi": "",
                "ai_analysis": "",
                "posisi_perusahaan": "NETRAL",
                "catatan_posisi": "Seimbang.",
            }
        ]
    }
    single_payload = {
        "status": "BERESIKO",
        "pasal_regulasi_terkait": "Pasal 2 UU 2",
        "penjelasan": "Fallback single.",
        "rekomendasi": "Perbaiki.",
        "ai_analysis": "Risiko.",
        "posisi_perusahaan": "MERUGIKAN",
        "catatan_posisi": "Kurang baik.",
    }

    with patch.object(
        compliance,
        "call_llm",
        side_effect=[json.dumps(partial_payload), json.dumps(single_payload)],
    ) as mock_llm:
        results = compliance.verify_clauses_batch(
            ctxs, "PKS", "PT A", "PT B", "Keuangan", "Kerja Sama"
        )

    assert mock_llm.call_count == 2
    assert [r["pasal"] for r in results] == ["Pasal 1", "Pasal 2"]
    assert [r["status"] for r in results] == ["SESUAI", "BERESIKO"]
    assert results[1]["penjelasan"] == "Fallback single."


def test_verify_clauses_batch_matches_by_pasal_label_when_id_omitted():
    ctxs = [_make_ctx(1), _make_ctx(2)]
    payload = {
        "results": [
            {
                "pasal": "Pasal 2",
                "status": "FATAL",
                "pasal_regulasi_terkait": "Pasal 2 UU 2",
                "penjelasan": "Matched by pasal label.",
                "rekomendasi": "Revisi.",
                "ai_analysis": "Tinggi.",
                "posisi_perusahaan": "MERUGIKAN",
                "catatan_posisi": "Merugikan.",
            },
            {
                "pasal": "Pasal 1",
                "status": "SESUAI",
                "pasal_regulasi_terkait": "Pasal 1 UU 1",
                "penjelasan": "Patuh.",
                "rekomendasi": "",
                "ai_analysis": "",
                "posisi_perusahaan": "NETRAL",
                "catatan_posisi": "Netral.",
            },
        ]
    }

    with patch.object(compliance, "call_llm", return_value=json.dumps(payload)) as mock_llm:
        results = compliance.verify_clauses_batch(
            ctxs, "PKS", "PT A", "PT B", "Keuangan", "Kerja Sama"
        )

    assert mock_llm.call_count == 1
    assert [r["status"] for r in results] == ["SESUAI", "FATAL"]


def test_batch_retrieve_clause_contexts_runs_single_rerank_and_single_amendment_lookup():
    clauses = [
        {"pasal": "Pasal 1", "deskripsi": "Ketentuan pembayaran layanan bulanan oleh pihak kedua."},
        {"pasal": "Pasal 2", "deskripsi": "Ketentuan kerahasiaan data pribadi pelanggan."},
    ]
    fake_fetched = [
        {
            "pasal_label": "Pasal 1",
            "desc": clauses[0]["deskripsi"],
            "auto_keep": [
                {
                    "row": {"dist": 0.20, "id": "c1", "regulation_id": 10, "jenis": "POJK", "nomor": "1/2024", "sektor": "Keuangan"},
                    "text": "Aturan pembayaran",
                    "reg_name": "POJK Nomor 1/2024",
                }
            ],
            "need_check": [
                {
                    "row": {"dist": 0.35, "id": "c2", "regulation_id": 20, "jenis": "UU", "nomor": "2/2024", "sektor": "Umum"},
                    "text": "Aturan borderline 1",
                    "reg_name": "UU Nomor 2/2024",
                }
            ],
        },
        {
            "pasal_label": "Pasal 2",
            "desc": clauses[1]["deskripsi"],
            "auto_keep": [],
            "need_check": [
                {
                    "row": {"dist": 0.38, "id": "c3", "regulation_id": 20, "jenis": "UU", "nomor": "27/2022", "sektor": "Umum"},
                    "text": "Aturan borderline 2",
                    "reg_name": "UU Nomor 27/2022",
                }
            ],
        },
    ]
    fake_reranker = _FakeReranker([1.5, -5.0])

    class _DummyConn:
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False

    with patch.object(compliance, "_fetch_clause_candidates", side_effect=fake_fetched), \
         patch("services.rag_service.get_reranker", return_value=fake_reranker), \
         patch.object(compliance.pg_service, "get_conn", return_value=_DummyConn()), \
         patch("services.freshness.live_verifier.get_amendment_chain", return_value={10: [], 20: []}) as mock_amend:
        out = compliance._batch_retrieve_clause_contexts(
            clauses, [[0.1], [0.2]], "PKS", "Keuangan", 0.45, "u1", set(), None
        )

    assert len(fake_reranker.calls) == 1
    assert len(fake_reranker.calls[0]) == 2
    assert mock_amend.call_count == 1
    assert set(mock_amend.call_args[0][1]) == {10, 20}
    assert len(out[0][1]["relevant_refs"]) == 2
    # Rank-only Top-K keeps borderline candidates even with negative logits
    # so the LLM verifier can decide whether they govern the clause.
    assert len(out[1][1]["relevant_refs"]) == 1


def test_extract_pasal_items_handles_bilingual_seg_prefixes():
    from services.rag_service import extract_pasal_items

    text = (
        "[seg_001] PASAL 1 RUANG LINGKUP\n"
        "[seg_002] Para pihak sepakat bekerja sama sebagaimana dimaksud dalam Pasal 2 perjanjian ini.\n\n"
        "[seg_003] PASAL 2 PEMBAYARAN\n"
        "[seg_004] Pembayaran dilakukan dalam 30 hari kalender setelah invoice diterima.\n"
    )
    items = extract_pasal_items(text)
    assert len(items) == 2
    assert [i["pasal"] for i in items] == ["Pasal 1", "Pasal 2"]


def test_extract_document_metadata_combined_single_llm_call():
    from services import rag_service

    payload = {
        "jenis_dokumen": "Perjanjian Kerja Sama",
        "archetype": "PKS",
        "pihak_pertama": "PT Lintasarta",
        "pihak_kedua": "PT Mitra",
        "sektor_bisnis": "teknologi",
        "pokok_perjanjian": "Penyediaan layanan jaringan.",
        "tanggal_pembuatan": "2026-01-15",
        "durasi_bulan": 24,
        "tanggal_berakhir": None,
    }
    with patch.object(rag_service, "call_llm", return_value=json.dumps(payload)) as mock_llm:
        doc_ctx, start_date, dur, end_date = rag_service.extract_document_metadata_combined(
            "PERJANJIAN KERJA SAMA antara PT Lintasarta dan PT Mitra."
        )

    assert mock_llm.call_count == 1
    assert doc_ctx["pihak_pertama"] == "PT Lintasarta"
    assert start_date == "2026-01-15"
    assert dur == 24
    assert end_date is None
