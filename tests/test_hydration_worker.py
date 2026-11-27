import os
import sys
import tempfile
from unittest.mock import MagicMock, patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

from services.freshness.status_updater import apply_status_transition
from services.scraper import hydrator


def _mock_conn_ctx(mock_conn):
    ctx = MagicMock()
    ctx.__enter__ = MagicMock(return_value=mock_conn)
    ctx.__exit__ = MagicMock(return_value=False)
    tx = MagicMock()
    tx.__enter__ = MagicMock(return_value=None)
    tx.__exit__ = MagicMock(return_value=False)
    mock_conn.transaction.return_value = tx
    return ctx


def test_claim_next_hydration_jobs_uses_skip_locked_and_priority():
    mock_conn = MagicMock()
    mock_conn.execute.return_value.fetchall.return_value = [
        {"id": "q1", "priority": 10, "portal_key": "bpk"},
        {"id": "q2", "priority": 0, "portal_key": "ojk"},
    ]
    with patch.object(hydrator.pg_service, "get_conn", return_value=_mock_conn_ctx(mock_conn)):
        claimed = hydrator.claim_next_hydration_jobs(limit=2)

    assert [c["id"] for c in claimed] == ["q1", "q2"]
    select_sql = mock_conn.execute.call_args_list[0][0][0]
    assert "FOR UPDATE SKIP LOCKED" in select_sql
    assert "ORDER BY priority DESC, created_at ASC" in select_sql
    update_sql = mock_conn.execute.call_args_list[1][0][0]
    assert "hydration_status = 'downloading'" in update_sql


def test_hydrate_single_job_skips_reembedding_on_sha256_match():
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(b"%PDF-1.4 duplicate-bytes")
        tmp_path = tmp.name

    try:
        mock_conn = MagicMock()
        mock_ctx = _mock_conn_ctx(mock_conn)
        row = {
            "id": "q_dup",
            "portal_key": "bpk",
            "jenis": "UU",
            "nomor": "27",
            "tahun": 2022,
            "tentang": "PDP",
            "source_url": "https://peraturan.bpk.go.id/Details/1",
            "pdf_url": "https://peraturan.bpk.go.id/Download/1.pdf",
            "legal_status": "berlaku",
            "attempt_count": 0,
        }
        with (
            patch.object(hydrator.pg_service, "get_conn", return_value=mock_ctx),
            patch.object(hydrator.pg_service, "execute") as mock_exec,
            patch.object(hydrator, "merge_or_replace_regulation", return_value=("inserted", 42, None)),
            patch.object(hydrator, "_upsert_kg_node_and_edges"),
            patch.object(hydrator, "_resolve_and_download_pdf", return_value=tmp_path),
            patch.object(hydrator, "_has_existing_hash_and_chunks", return_value=99),
            patch.object(hydrator, "_ingest_pdf_for_regulation") as mock_ingest,
        ):
            outcome = hydrator.hydrate_single_job(row)

        assert outcome == "dedup_skipped"
        mock_ingest.assert_not_called()
        assert any("dedup_merged" in str(call) for call in mock_exec.call_args_list)
    finally:
        os.remove(tmp_path)


def test_hydrate_single_job_auto_publishes_ocr_vlm_path():
    with tempfile.NamedTemporaryFile(delete=False, suffix=".pdf") as tmp:
        tmp.write(b"%PDF-1.4 scanned-bytes")
        tmp_path = tmp.name

    try:
        mock_conn = MagicMock()
        mock_ctx = _mock_conn_ctx(mock_conn)
        row = {
            "id": "q_ocr",
            "portal_key": "ojk",
            "jenis": "POJK",
            "nomor": "11",
            "tahun": 2024,
            "tentang": "OJK Test",
            "source_url": "https://jdih.ojk.go.id/Details/2",
            "pdf_url": "",
            "legal_status": "berlaku",
            "attempt_count": 0,
        }
        with (
            patch.object(hydrator.pg_service, "get_conn", return_value=mock_ctx),
            patch.object(hydrator.pg_service, "execute") as mock_exec,
            patch.object(hydrator, "merge_or_replace_regulation", return_value=("inserted", 55, None)),
            patch.object(hydrator, "_upsert_kg_node_and_edges"),
            patch.object(hydrator, "_resolve_and_download_pdf", return_value=tmp_path),
            patch.object(hydrator, "_has_existing_hash_and_chunks", return_value=None),
            patch.object(hydrator, "measure_pdf_text_density", return_value=(42.0, True)),
            patch.object(hydrator, "_ingest_pdf_for_regulation", return_value=12),
        ):
            outcome = hydrator.hydrate_single_job(row)

        assert outcome == "indexed"
        final_call_args = mock_exec.call_args_list[-1][0]
        assert "hydration_status = 'indexed'" in final_call_args[0]
        assert "ocr_vlm" in final_call_args[1]
    finally:
        os.remove(tmp_path)


def test_schedule_retry_and_terminal_failure():
    with patch.object(hydrator.pg_service, "execute") as mock_exec:
        r1 = hydrator._schedule_retry_or_fail("q_err", 0, "timeout")
        r4 = hydrator._schedule_retry_or_fail("q_err", 3, "timeout")

    assert r1 == "retried"
    assert "make_interval(mins => %s)" in mock_exec.call_args_list[0][0][0]
    assert mock_exec.call_args_list[0][0][1][2] == 5

    assert r4 == "failed"
    assert "hydration_status = 'failed'" in mock_exec.call_args_list[1][0][0]


def test_status_transition_dicabut_emits_workspace_notification():
    mock_conn = MagicMock()
    mock_conn.execute.side_effect = [
        MagicMock(fetchone=MagicMock(return_value={"id": 10, "legal_status": "berlaku", "status_note": None})),
        MagicMock(),  # UPDATE regulations
        MagicMock(),  # UPDATE chunks
        MagicMock(),  # INSERT regulation_status_history
        MagicMock(fetchone=MagicMock(return_value={"?column?": 1})),  # information_schema check
        MagicMock(fetchall=MagicMock(return_value=[{"report_id": "rep-1", "user_id": "u-1"}])),  # affected workspaces
        MagicMock(),  # INSERT document_notifications
    ]

    changed = apply_status_transition(
        mock_conn,
        regulation_id=10,
        new_status="dicabut",
        trigger_source="heartbeat_worker",
    )

    assert changed is True
    notif_sql = mock_conn.execute.call_args_list[-1][0][0]
    assert "INSERT INTO document_notifications" in notif_sql
    assert "regulation_status_changed" in notif_sql
