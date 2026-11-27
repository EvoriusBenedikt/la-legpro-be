import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

import pytest

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services.scraper import url_preview


def _mock_conn_ctx(mock_conn):
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_conn)
    ctx.__exit__ = MagicMock(return_value=False)
    tx = MagicMock()
    tx.__enter__ = MagicMock(return_value=None)
    tx.__exit__ = MagicMock(return_value=False)
    mock_conn.transaction.return_value = tx
    return ctx


def test_start_url_preview_returns_202_payload_without_writing_chunks():
    with (
        patch.object(
            url_preview.pg_service,
            "query_one",
            side_effect=[{"cnt": 0}, None],
        ),
        patch.object(url_preview.pg_service, "execute") as mock_exec,
        patch.object(url_preview, "log_audit"),
        patch.object(url_preview._PREVIEW_EXECUTOR, "submit") as mock_submit,
    ):
        res = url_preview.start_url_preview("rep-1", "u-1", "https://example.com/privacy")

    assert res["status"] == "fetching"
    assert "preview_id" in res
    assert "INSERT INTO reference_previews" in mock_exec.call_args_list[0][0][0]
    mock_submit.assert_called_once()


def test_commit_url_preview_returns_410_on_expired_and_409_on_committed():
    # Expired / missing
    conn_exp = MagicMock()
    conn_exp.execute.side_effect = [
        MagicMock(fetchone=MagicMock(return_value=None)),
        MagicMock(fetchone=MagicMock(return_value={"status": "ready"})),
    ]
    with patch.object(url_preview.pg_service, "get_conn", return_value=_mock_conn_ctx(conn_exp)):
        with pytest.raises(url_preview.PreviewStateError) as exc_exp:
            url_preview.commit_url_preview("rep-1", "u-1", "prev-1")
    assert exc_exp.value.status_code == 410

    # Double-click / already committed -> 409
    conn_dup = MagicMock()
    conn_dup.execute.side_effect = [
        MagicMock(fetchone=MagicMock(return_value=None)),
        MagicMock(fetchone=MagicMock(return_value={"status": "committed"})),
    ]
    with patch.object(url_preview.pg_service, "get_conn", return_value=_mock_conn_ctx(conn_dup)):
        with pytest.raises(url_preview.PreviewStateError) as exc_dup:
            url_preview.commit_url_preview("rep-1", "u-1", "prev-1")
    assert exc_dup.value.status_code == 409


def test_get_workspace_reference_preview_prefers_extracted_md():
    with tempfile.NamedTemporaryFile(delete=False, suffix=".md", mode="w", encoding="utf-8") as f:
        f.write("# Privacy Policy\n\nClean full markdown without overlap.")
        md_path = f.name
    try:
        with (
            patch.object(
                url_preview.pg_service,
                "query",
                return_value=[{"id": "internal_abc12345_0", "text": "Chunk slice text", "window_context": None, "judul": "Privacy"}],
            ),
            patch.object(
                url_preview.pg_service,
                "query_one",
                side_effect=[
                    {
                        "upload_id": "abc12345",
                        "title": "Privacy Policy",
                        "source_type": "url",
                        "source_url_sanitized": "https://example.com/privacy",
                        "format": "html",
                        "stats_json": {"word_count": 6},
                        "markdown_path": md_path,
                        "fetched_at": None,
                    },
                    None,
                ],
            ),
        ):
            res = url_preview.get_workspace_reference_preview("rep-1", "abc12345", "u-1")

        assert res is not None
        assert res["content_markdown"] == "# Privacy Policy\n\nClean full markdown without overlap."
        assert len(res["chunks"]) == 1
        assert res["chunks"][0]["index"] == 1
    finally:
        os.remove(md_path)
