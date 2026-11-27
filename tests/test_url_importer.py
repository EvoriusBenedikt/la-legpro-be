import os
import sys
from unittest.mock import MagicMock, patch

import pytest

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services.scraper.reg_search import parse_regulation_query
from services.scraper.url_importer import (
    UnsafeUrlError,
    import_url_to_workspace,
    recognize_portal,
    validate_safe_https_url,
)


def test_parse_regulation_query_uupdp():
    parsed = parse_regulation_query("UU PDP 27/2022")
    assert parsed["jenis"] == "UU"
    assert parsed["nomor"] == "27"
    assert parsed["tahun"] == 2022
    assert "Pelindungan Data Pribadi" in parsed["keywords"]


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://peraturan.bpk.go.id/Details/1",
        "https://127.0.0.1/admin",
        "https://169.254.169.254/latest/meta-data/",
        "https://10.0.0.5/internal.pdf",
        "https://192.168.1.10/secret.pdf",
        "https://localhost/test.pdf",
    ],
)
def test_validate_safe_https_url_blocks_ssrf(bad_url):
    with pytest.raises(UnsafeUrlError):
        validate_safe_https_url(bad_url)


def test_validate_safe_https_url_blocks_private_dns_resolution():
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("172.16.0.10", 443))]):
        with pytest.raises(UnsafeUrlError):
            validate_safe_https_url("https://evil-rebind.example.com/doc.pdf")


def test_recognize_portal_matches_bpk_and_ojk():
    bpk = recognize_portal("https://peraturan.bpk.go.id/Details/229798/uu-no-27-tahun-2022")
    ojk = recognize_portal("https://jdih.ojk.go.id/id/peraturan/123")
    unknown = recognize_portal("https://example.com/policy.pdf")
    assert bpk is not None and bpk.source_key == "bpk"
    assert ojk is not None and ojk.source_key == "ojk"
    assert unknown is None


def test_known_portal_url_promotes_to_catalog_queue():
    with (
        patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("103.10.10.10", 443))]),
        patch("services.scraper.url_importer.pg_service.execute") as mock_exec,
    ):
        res = import_url_to_workspace(
            report_id="rep-123",
            user_id="user-1",
            raw_url="https://peraturan.bpk.go.id/Details/229798/uu-no-27-tahun-2022",
        )

    assert res["source_type"] == "catalog_regulation"
    assert res["sync_status"] == "syncing"
    assert res["portal_label"] == "JDIH BPK"
    assert "INSERT INTO scraper_crawl_queue" in mock_exec.call_args_list[0][0][0]
    assert "INSERT INTO workspace_references" in mock_exec.call_args_list[1][0][0]
