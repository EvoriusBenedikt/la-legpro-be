"""Unit tests for Category 1: External Regulation Analysis & Verification (Cases 1-7).

Uses ONLY synthetic in-memory fixtures and mocked pg_service calls.
"""
from datetime import date
import sys
from pathlib import Path

import pytest

# Ensure la-legpro-be/api is importable when running from repo root
_API_DIR = Path(__file__).resolve().parents[1] / "api"
if str(_API_DIR) not in sys.path:
    sys.path.insert(0, str(_API_DIR))


def test_case1_topic_search_plan_and_prompt():
    from services.regulation_analysis import (
        analyze_regulation_query,
        build_regulation_prompt_addendum,
    )

    plan = analyze_regulation_query(
        "Carikan seluruh ketentuan regulator yang berkaitan dengan kebijakan pengamanan informasi Bank."
    )
    assert "topic_search" in plan.intents
    assert plan.retrieval_opts["hybrid_cag"] is False
    assert plan.retrieval_opts["per_doc_cap"] == 3
    assert plan.retrieval_opts["n_results"] >= 12

    addendum = build_regulation_prompt_addendum(plan, {})
    assert "CASE 1" in addendum
    assert "Status Keberlakuan" in addendum


def test_case2_canonicalizer_padk_and_verbatim_lookup(monkeypatch):
    from services import pg_service
    from services.regulation_analysis import (
        analyze_regulation_query,
        build_regulation_prompt_addendum,
        enrich_contexts_for_plan,
    )
    from services.scraper.canonicalizer import normalize_jenis

    assert normalize_jenis("PADK") == "PADK"
    assert normalize_jenis("Peraturan Anggota Dewan Komisioner") == "PADK"
    assert normalize_jenis("PADG") == "PADG"
    assert normalize_jenis("SEBI") == "SEBI"

    plan = analyze_regulation_query(
        "Berikan kutipan asli Pasal 5 Ayat (2) PADK 1 Tahun 2026."
    )
    assert "verbatim_quote" in plan.intents
    assert len(plan.article_refs) == 1
    ref = plan.article_refs[0]
    assert (ref.jenis, ref.nomor, ref.tahun, ref.pasal, ref.ayat) == (
        "PADK",
        "1",
        2026,
        "5",
        "2",
    )

    exact_text = (
        "Pasal 5\n(1) Bank wajib menjaga keamanan data.\n"
        "(2) Bank wajib menerapkan enkripsi ujung ke ujung pada transaksi elektronik."
    )

    def fake_query(sql, params=None):
        if "FROM regulations" in sql:
            return [
                {
                    "id": 101,
                    "jenis": "PADK",
                    "nomor": "1",
                    "tahun": 2026,
                    "judul": "Keamanan Transaksi Elektronik (Sintetis)",
                    "local_path": "padk_1_2026_sintetis.pdf",
                    "legal_status": "berlaku",
                    "effective_date": date(2026, 1, 15),
                    "promulgation_date": date(2026, 1, 10),
                    "status_note": None,
                    "detail_url": "https://example.invalid/padk-1-2026",
                    "canonical_key": "PADK|1|2026",
                }
            ]
        if "FROM chunks" in sql:
            return [
                {
                    "id": "chunk_padk_5",
                    "doc_id": "101",
                    "text": exact_text,
                    "window_context": "NOISY NEIGHBOR TEXT\n" + exact_text,
                    "jenis": "PADK",
                    "nomor": "1 Tahun 2026",
                    "sektor": "Perbankan",
                    "judul": "Keamanan Transaksi Elektronik (Sintetis)",
                    "pasal_number": "5",
                    "page_start": 4,
                    "page_end": 5,
                }
            ]
        return []

    monkeypatch.setattr(pg_service, "query", fake_query)

    ctxs, meta = enrich_contexts_for_plan(plan, [], excluded=set())
    assert len(ctxs) >= 1
    assert ctxs[0]["id"] == "chunk_padk_5"
    # Verbatim mode must strip window_context noise and keep exact raw text
    assert ctxs[0]["window_context"] == exact_text
    assert ctxs[0]["page_start"] == 4
    assert ctxs[0]["page_end"] == 5
    assert ctxs[0]["filename"] == "padk_1_2026_sintetis.pdf"
    assert meta["exact_matches"]

    addendum = build_regulation_prompt_addendum(plan, meta)
    assert "### Kutipan Asli (Verbatim)" in addendum
    assert "### Catatan / Interpretasi AI" in addendum


def test_case3_verify_user_quote_mutations():
    from services.regulation_analysis import verify_user_quote

    canonical_chunk = {
        "id": "c_p5",
        "doc_id": "201",
        "pasal_number": "5",
        "text": (
            "Pasal 5 (1) Bank wajib melakukan pengujian keamanan siber paling sedikit "
            "1 (satu) kali dalam 1 (satu) tahun dan melaporkan hasilnya kepada OJK."
        ),
    }

    # (a) Word swap: wajib -> dapat
    res_swap = verify_user_quote(
        "Bank dapat melakukan pengujian keamanan siber paling sedikit 1 (satu) kali dalam 1 (satu) tahun dan melaporkan hasilnya kepada OJK.",
        [canonical_chunk],
        claimed_pasal="5",
    )
    assert res_swap.verdict == "TIDAK_SESUAI"
    assert any("wajib" in d or "dapat" in d for d in res_swap.differences)

    # (b) Omitted obligation clause
    res_omit = verify_user_quote(
        "Bank wajib melakukan pengujian keamanan siber paling sedikit 1 (satu) kali dalam 1 (satu) tahun.",
        [canonical_chunk],
        claimed_pasal="5",
    )
    assert res_omit.verdict == "TIDAK_SESUAI"
    assert len(res_omit.differences) > 0

    # (c) Wrong Pasal number (claims Pasal 12, actual is Pasal 5)
    res_wrong_pasal = verify_user_quote(
        "Bank wajib melakukan pengujian keamanan siber paling sedikit 1 (satu) kali dalam 1 (satu) tahun dan melaporkan hasilnya kepada OJK.",
        [canonical_chunk],
        claimed_pasal="12",
    )
    assert res_wrong_pasal.verdict == "TIDAK_SESUAI"
    assert any("Pasal 12" in d for d in res_wrong_pasal.differences)

    # (d) Exact match
    res_exact = verify_user_quote(
        "Bank wajib melakukan pengujian keamanan siber paling sedikit 1 (satu) kali dalam 1 (satu) tahun dan melaporkan hasilnya kepada OJK.",
        [canonical_chunk],
        claimed_pasal="5",
    )
    assert res_exact.verdict == "SESUAI"
    assert res_exact.differences == []


def test_case4_expand_intra_doc_cross_references(monkeypatch):
    from services import pg_service
    from services.regulation_analysis import expand_intra_doc_cross_references

    base_chunk = {
        "id": "c_p10",
        "doc_id": "301",
        "pasal_number": "10",
        "text": "Pasal 10 Bank wajib menerapkan enkripsi pada seluruh sistem informasi, kecuali sebagaimana dimaksud pada Pasal 14.",
    }
    exc_chunk = {
        "id": "c_p14",
        "doc_id": "301",
        "pasal_number": "14",
        "text": "Pasal 14 Ketentuan kewajiban enkripsi dikecualikan bagi sistem pengujian internal terisolasi.",
        "window_context": "Pasal 14 ...",
        "jenis": "POJK",
        "nomor": "11 Tahun 2022",
        "sektor": "Perbankan",
        "judul": "Ketahanan Siber (Sintetis)",
        "page_start": 9,
        "page_end": 9,
    }

    monkeypatch.setattr(pg_service, "query", lambda sql, params=None: [exc_chunk])

    expanded = expand_intra_doc_cross_references([base_chunk], excluded=set())
    ids = [c["id"] for c in expanded]
    assert "c_p10" in ids
    assert "c_p14" in ids


def test_case5_version_comparison_and_effective_status(monkeypatch):
    from services import pg_service
    from services.regulation_analysis import (
        analyze_regulation_query,
        build_regulation_prompt_addendum,
        enrich_contexts_for_plan,
    )
    from services.scraper.canonicalizer import (
        normalize_legal_status,
        resolve_effective_status,
    )

    assert normalize_legal_status("Belum Berlaku") == "belum_berlaku"
    assert normalize_legal_status("Akan berlaku efektif") == "belum_berlaku"
    assert (
        resolve_effective_status("berlaku", date(2027, 6, 1), today=date(2026, 12, 2))
        == "belum_berlaku"
    )
    assert (
        resolve_effective_status("berlaku", date(2025, 1, 1), today=date(2026, 12, 2))
        == "berlaku"
    )
    assert (
        resolve_effective_status("dicabut", date(2020, 1, 1), today=date(2026, 12, 2))
        == "dicabut"
    )

    plan = analyze_regulation_query(
        "Bandingkan perubahan ketentuan antara POJK 38 Tahun 2016 dan POJK 11 Tahun 2022."
    )
    assert "version_comparison" in plan.intents
    assert plan.retrieval_opts["include_inactive"] is True
    assert plan.retrieval_opts["hybrid_cag"] is False

    old_chunk = {
        "id": "c_old",
        "doc_id": "401",
        "jenis": "POJK",
        "nomor": "38 Tahun 2016",
        "text": "Pasal 2 Bank wajib menyampaikan laporan insiden dalam 7 hari kerja.",
        "legal_status": "dicabut",
    }

    def fake_query(sql, params=None):
        if "FROM regulation_relations" in sql:
            return [
                {
                    "source_regulation_id": 401,
                    "source_canonical_key": "POJK|38|2016",
                    "target_regulation_id": 402,
                    "target_canonical_key": "POJK|11|2022",
                    "relation_type": "REPEALED_BY",
                    "note": "Dicabut oleh POJK 11/2022",
                }
            ]
        if "FROM regulations" in sql and "id = ANY" in sql:
            return [
                {
                    "id": 402,
                    "jenis": "POJK",
                    "nomor": "11",
                    "tahun": 2022,
                    "judul": "Ketahanan Siber Bank Umum (Sintetis)",
                    "local_path": "pojk_11_2022.pdf",
                    "legal_status": "berlaku",
                    "effective_date": date(2022, 7, 7),
                    "promulgation_date": date(2022, 7, 7),
                    "status_note": None,
                    "detail_url": None,
                    "canonical_key": "POJK|11|2022",
                }
            ]
        if "FROM chunks" in sql and "doc_id = ANY" in sql:
            return [
                {
                    "id": "c_new",
                    "doc_id": "402",
                    "text": "Pasal 21 Bank wajib menyampaikan notifikasi awal insiden dalam 1x24 jam.",
                    "window_context": "Pasal 21 ...",
                    "jenis": "POJK",
                    "nomor": "11 Tahun 2022",
                    "sektor": "Perbankan",
                    "judul": "Ketahanan Siber Bank Umum (Sintetis)",
                    "pasal_number": "21",
                    "page_start": 12,
                    "page_end": 12,
                }
            ]
        return []

    monkeypatch.setattr(pg_service, "query", fake_query)

    ctxs, meta = enrich_contexts_for_plan(plan, [old_chunk], excluded=set())
    assert {c["doc_id"] for c in ctxs} == {"401", "402"}
    assert len(meta["relations"]) == 1
    assert meta["relations"][0]["relation_type"] == "REPEALED_BY"

    addendum = build_regulation_prompt_addendum(plan, meta)
    assert "Ketentuan Lama & Rujukan" in addendum
    assert "Belum Berlaku" in addendum


def test_case6_cross_regulation_consolidation_prompt():
    from services.regulation_analysis import (
        analyze_regulation_query,
        build_regulation_prompt_addendum,
    )

    plan = analyze_regulation_query(
        "Gabungkan seluruh kewajiban pelaporan insiden lintas regulasi dari POJK 11 Tahun 2022 dan UU 27 Tahun 2022."
    )
    assert "cross_regulation" in plan.intents
    assert plan.retrieval_opts["hybrid_cag"] is False
    assert plan.retrieval_opts["per_doc_cap"] == 3

    addendum = build_regulation_prompt_addendum(plan, {})
    assert "CASE 6" in addendum
    assert "Perbedaan Pengaturan Antar-Regulasi" in addendum


def test_case7_missing_article_anti_hallucination_guard(monkeypatch):
    from services import pg_service
    from services.regulation_analysis import (
        analyze_regulation_query,
        build_regulation_prompt_addendum,
        enrich_contexts_for_plan,
    )

    plan = analyze_regulation_query(
        "Jelaskan isi Pasal 999 Ayat (5) PADK 1 Tahun 2026."
    )
    assert len(plan.article_refs) == 1
    assert plan.article_refs[0].pasal == "999"
    assert plan.article_refs[0].ayat == "5"

    def fake_query(sql, params=None):
        if "FROM regulations" in sql:
            return [
                {
                    "id": 101,
                    "jenis": "PADK",
                    "nomor": "1",
                    "tahun": 2026,
                    "judul": "PADK Sintetis",
                    "local_path": "padk_1_2026.pdf",
                    "legal_status": "berlaku",
                    "effective_date": None,
                    "promulgation_date": None,
                    "status_note": None,
                    "detail_url": None,
                    "canonical_key": "PADK|1|2026",
                }
            ]
        if "SELECT DISTINCT pasal_number" in sql:
            return [{"pasal_number": "1"}, {"pasal_number": "5"}]
        return []

    monkeypatch.setattr(pg_service, "query", fake_query)

    related_chunk = {
        "id": "c_rel_5",
        "doc_id": "101",
        "pasal_number": "5",
        "text": "Pasal 5 mengatur enkripsi data.",
    }
    ctxs, meta = enrich_contexts_for_plan(plan, [related_chunk], excluded=set())
    assert len(meta["missing_checks"]) == 1
    mc = meta["missing_checks"][0]
    assert mc["found"] is False
    assert mc["doc_found"] is True
    assert mc["available_pasal"] == ["1", "5"]

    addendum = build_regulation_prompt_addendum(plan, meta)
    assert "PERINGATAN ANTI-HALUSINASI" in addendum
    assert "Pasal 999 Ayat (5)" in addendum
    assert "Pasal Terkait yang Tersedia di Dokumen" in addendum
