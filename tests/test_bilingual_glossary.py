"""Unit tests for bilingual terminology glossary extraction and consistency checking."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))

from services.bilingual_glossary import (
    check_terminology_consistency,
    extract_bilingual_glossary,
    extract_segments_from_editor_html,
    format_glossary_prompt_block,
)


def test_deterministic_extraction_from_definition_rows():
    segments = [
        {
            "segment_id": "seg_001",
            "type": "section_header",
            "en": "ARTICLE 1 DEFINITIONS",
            "id": "PASAL 1 DEFINISI",
        },
        {
            "segment_id": "seg_002",
            "type": "paired_clause",
            "en": "Business Day means a day other than Saturday or Sunday or a national holiday in Jakarta.",
            "id": "Hari Kerja berarti suatu hari selain hari Sabtu atau Minggu atau hari libur nasional di Jakarta.",
        },
        {
            "segment_id": "seg_003",
            "type": "paired_clause",
            "en": "Partner Revenue Share means the portion of fee from the Service Fee.",
            "id": "Bagian Pendapatan Mitra berarti suatu biaya yang merupakan bagian dari Biaya Layanan.",
        },
    ]

    glossary = extract_bilingual_glossary(segments, allow_llm_fallback=False)
    assert len(glossary) == 2
    assert glossary[0]["en"] == "Business Day"
    assert glossary[0]["id_term"] == "Hari Kerja"
    assert glossary[1]["en"] == "Partner Revenue Share"
    assert glossary[1]["id_term"] == "Bagian Pendapatan Mitra"


def test_case_insensitive_and_plural_affix_matching():
    glossary = [
        {"id": "1", "en": "Business Day", "id_term": "Hari Kerja", "source": "auto", "segment_id": "seg_001"},
        {"id": "2", "en": "Party", "id_term": "Pihak", "source": "auto", "segment_id": "seg_002"},
    ]
    segments = [
        {
            "segment_id": "seg_001",
            "type": "paired_clause",
            "en": "Business Day means a weekday.",
            "id": "Hari Kerja berarti hari biasa.",
        },
        {
            "segment_id": "seg_003",
            "type": "paired_clause",
            "en": "Payment is due within 5 business days after invoice.",
            "id": "Pembayaran jatuh tempo dalam 5 hari-hari kerja setelah faktur.",
        },
        {
            "segment_id": "seg_004",
            "type": "paired_clause",
            "en": "Both Parties agree to settle within 3 Business Days.",
            "id": "Para Pihak sepakat menyelesaikan dalam 3 hari bisnis.",
        },
    ]

    mismatches = check_terminology_consistency(segments, glossary, verify_with_llm=False)
    # seg_003 should PASS (business days <-> hari-hari kerja)
    # seg_004 should FAIL for Business Day -> expected Hari Kerja (got "hari bisnis")
    assert len(mismatches) == 1
    assert mismatches[0]["segment_id"] == "seg_004"
    assert mismatches[0]["direction"] == "en_to_id"
    assert mismatches[0]["source_term"] == "Business Day"
    assert mismatches[0]["expected_term"] == "Hari Kerja"


def test_extract_segments_from_editor_html():
    html = """
    <table class="bilingual-contract-table" data-column-order="en,id">
      <tr class="bilingual-section-row"><td colspan="2">ARTICLE 2 / PASAL 2</td></tr>
      <tr class="bilingual-clause-row">
        <td class="col-en">Notice must be sent within 5 Business Days.</td>
        <td class="col-id">Pemberitahuan dikirim dalam 5 hari usaha.</td>
      </tr>
    </table>
    """
    segs = extract_segments_from_editor_html(html)
    assert len(segs) == 2
    assert segs[0]["type"] == "section_header"
    assert segs[1]["type"] == "paired_clause"
    assert "Business Days" in segs[1]["en"]
    assert "hari usaha" in segs[1]["id"]


def test_format_glossary_prompt_block():
    block = format_glossary_prompt_block([{"en": "Business Day", "id_term": "Hari Kerja"}])
    assert '"Business Day" ↔ "Hari Kerja"' in block
    assert "MANDATORY BILINGUAL TERMINOLOGY GLOSSARY" in block


def test_longest_match_prevents_subterm_false_positives():
    glossary = [
        {"id": "1", "en": "Services", "id_term": "Layanan", "source": "auto"},
        {"id": "2", "en": "Service Fee", "id_term": "Biaya Layanan", "source": "auto"},
        {"id": "3", "en": "Partner Revenue Share", "id_term": "Bagian Pendapatan Mitra", "source": "auto"},
        {"id": "4", "en": "Service User", "id_term": "Pengguna Layanan", "source": "auto"},
    ]
    segments = [
        {
            "segment_id": "seg_010",
            "type": "paired_clause",
            "en": "Partner Revenue Share means the portion of fee from the Service Fee.",
            "id": "Bagian Pendapatan Mitra berarti suatu biaya yang merupakan bagian dari Biaya Layanan.",
        },
        {
            "segment_id": "seg_011",
            "type": "paired_clause",
            "en": "Submit the list of all Mitra to IAB.",
            "id": "Menyampaikan daftar seluruh Pengguna Layanan kepada IAB.",
        },
    ]

    mismatches = check_terminology_consistency(segments, glossary, verify_with_llm=False)
    # seg_010 must have ZERO mismatches (Biaya Layanan <-> Service Fee must not trigger Services <-> Layanan)
    # seg_011 must flag ONLY Pengguna Layanan -> Service User, NOT a duplicate Layanan -> Services
    assert len(mismatches) == 1
    assert mismatches[0]["segment_id"] == "seg_011"
    assert mismatches[0]["source_term"] == "Pengguna Layanan"
    assert mismatches[0]["expected_term"] == "Service User"


def test_all_caps_title_row_skipped():
    glossary = [{"id": "1", "en": "Services", "id_term": "Layanan", "source": "auto"}]
    segments = [
        {
            "segment_id": "row_000",
            "type": "paired_clause",
            "en": "COOPERATION AGREEMENT ON PRODUCT MARKETING SERVICES",
            "id": "PERJANJIAN KERJASAMA PEMASARAN PRODUK",
        },
    ]
    assert check_terminology_consistency(segments, glossary, verify_with_llm=False) == []
