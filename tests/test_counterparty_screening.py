import os
import sys
from unittest.mock import MagicMock, patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services.counterparty import adapters, screener
from services.counterparty.normalizer import (
    extract_party_names,
    normalize_company_name,
    score_party_match,
)


def test_normalize_company_name_strips_punctuation_and_suffixes():
    assert normalize_company_name("PT. Teknologi Cerdas Indonesia, Tbk.") == "PT TEKNOLOGI CERDAS INDONESIA"
    assert normalize_company_name("PT Solusi Masa Depan (Persero)") == "PT SOLUSI MASA DEPAN"


def test_extract_party_names_deduplicates_canonical():
    names = extract_party_names(
        "PT. Solusi Masa Depan",
        {"ringkasan": {"pihak_pertama": "PT Solusi Masa Depan", "pihak_kedua": "PT Teknologi Cerdas Indonesia"}},
    )
    assert len(names) == 2


def test_score_party_match_requires_structured_similarity():
    assert score_party_match("PT TEKNOLOGI CERDAS INDONESIA", "PT. Teknologi Cerdas Indonesia") == "exact"
    assert score_party_match("PT TEKNOLOGI CERDAS INDONESIA", "PT Teknologi Cerdas Indonesa") == "likely"
    assert score_party_match("PT TEKNOLOGI CERDAS INDONESIA", "PT Lain Yang Berbeda") is None


def test_screening_uses_7_day_ttl_cache_on_fresh_entity():
    mock_conn = MagicMock()
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_conn)
    ctx.__exit__ = MagicMock(return_value=False)
    tx = MagicMock()
    tx.__enter__ = MagicMock(return_value=None)
    tx.__exit__ = MagicMock(return_value=False)
    mock_conn.transaction.return_value = tx

    fresh_entity = {
        "id": "ent-1",
        "canonical_name": "PT SOLUSI MASA DEPAN",
        "is_fresh": True,
    }
    with (
        patch.object(screener.pg_service, "get_conn", return_value=ctx),
        patch.object(screener, "_upsert_entity_and_link", return_value=fresh_entity),
        patch.object(screener, "_run_adapters_parallel") as mock_adapters,
    ):
        res = screener.screen_workspace_counterparties("rep-1", ["PT Solusi Masa Depan"])

    assert res == {"checked_entities": 1, "cache_hits": 1, "external_runs": 0}
    mock_adapters.assert_not_called()


def test_inaproc_and_putusan_return_partial_error_on_timeout():
    with patch("services.counterparty.adapters.requests.get", side_effect=TimeoutError("read timed out")):
        r1 = adapters.screen_inaproc_blacklist("PT TEST")
        r2 = adapters.screen_putusan_ma("PT TEST")

    assert r1["status"] == "partial_error"
    assert r2["status"] == "partial_error"
