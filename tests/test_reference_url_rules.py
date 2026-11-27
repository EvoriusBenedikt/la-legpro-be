import os
import sys
import tempfile
import zipfile
from unittest.mock import MagicMock, patch

import pytest

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services import safe_fetcher, url_extractor
from services.scraper import url_importer


def test_sanitize_and_normalize_url_strips_tracking_and_redacts_secrets():
    fetch_url, sanitized_url, h1 = safe_fetcher.sanitize_and_normalize_url(
        "https://Example.com/policy.pdf?utm_source=mail&fbclid=123&token=secret99&page=2"
    )
    assert "utm_source" not in fetch_url
    assert "fbclid" not in fetch_url
    assert "token=secret99" in fetch_url
    assert "token=REDACTED" in sanitized_url
    assert "page=2" in sanitized_url
    assert len(h1) == 64


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://example.com/doc.pdf",
        "https://user:pass@example.com/doc.pdf",
        "https://example.com:8443/doc.pdf",
    ],
)
def test_sanitize_rejects_non_https_credentials_and_non_443_ports(bad_url):
    with pytest.raises(safe_fetcher.SafeFetchError):
        safe_fetcher.sanitize_and_normalize_url(bad_url)


@pytest.mark.parametrize("bad_ip", ["127.0.0.1", "169.254.169.254", "10.0.0.5", "192.168.1.1", "::1", "::ffff:127.0.0.1"])
def test_resolve_and_validate_global_ip_blocks_non_global(bad_ip):
    with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", (bad_ip, 443))]):
        with pytest.raises(safe_fetcher.SafeFetchError):
            safe_fetcher.resolve_and_validate_global_ip("evil.example.com", 443)


def test_url_extractor_blocks_auth_wall_and_short_spa_shell():
    with tempfile.NamedTemporaryFile(delete=False, suffix=".html", mode="w", encoding="utf-8") as f:
        f.write("<html><body><form><input type='password' name='pw'/></form></body></html>")
        auth_path = f.name

    with tempfile.NamedTemporaryFile(delete=False, suffix=".html", mode="w", encoding="utf-8") as f:
        f.write("<html><body><div id='root'>Loading...</div></body></html>")
        spa_path = f.name

    try:
        with pytest.raises(url_extractor.UrlExtractionError) as exc1:
            url_extractor.extract_url_payload(auth_path, "https://example.com/doc", "text/html")
        assert exc1.value.outcome == "blocked_auth_wall"

        with pytest.raises(url_extractor.UrlExtractionError) as exc2:
            url_extractor.extract_url_payload(spa_path, "https://example.com/app", "text/html")
        assert exc2.value.outcome == "rejected_too_short"
    finally:
        os.remove(auth_path)
        os.remove(spa_path)


def test_url_extractor_blocks_docx_zip_bomb():
    with tempfile.NamedTemporaryFile(delete=False, suffix=".docx") as f:
        path = f.name
    try:
        with zipfile.ZipFile(path, "w") as zf:
            zf.writestr("word/document.xml", "<w:document/>")

        fake_info = MagicMock(file_size=85 * 1024 * 1024)
        with patch("zipfile.ZipFile.infolist", return_value=[fake_info]):
            with pytest.raises(url_extractor.UrlExtractionError) as exc:
                url_extractor.extract_url_payload(path, "https://example.com/bomb.docx")
        assert exc.value.outcome == "rejected_zip_bomb"
    finally:
        os.remove(path)


def test_enqueue_enforces_workspace_quota_and_returns_202_payload():
    with (
        patch.object(url_importer, "reap_stale_url_imports", return_value=0),
        patch.object(url_importer.pg_service, "query_one", return_value={"cnt": 10}),
        patch.object(url_importer, "log_audit"),
    ):
        with pytest.raises(url_importer.QuotaExceededError):
            url_importer.enqueue_workspace_url_import("rep-1", "u-1", "https://example.com/policy.pdf")

    with (
        patch.object(url_importer, "reap_stale_url_imports", return_value=0),
        patch.object(
            url_importer.pg_service,
            "query_one",
            side_effect=[{"cnt": 2}, {"cnt": 1}, None],
        ),
        patch.object(url_importer.pg_service, "execute"),
        patch.object(url_importer, "log_audit"),
        patch.object(url_importer._URL_EXECUTOR, "submit") as mock_submit,
    ):
        res = url_importer.enqueue_workspace_url_import("rep-1", "u-1", "https://example.com/policy.pdf")

    assert res["status"] == "fetching"
    assert res["source_type"] == "url"
    assert res["quota_used"] == 3
    assert res["quota_limit"] == 10
    mock_submit.assert_called_once()
