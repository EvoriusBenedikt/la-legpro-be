"""Unit & router tests for immutable AI Q&A + feedback audit logging."""
import asyncio
from datetime import datetime, timezone
import os
import sys
from unittest.mock import patch

import pytest
from fastapi import HTTPException

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))

import psycopg_pool  # noqa: E402


class _DummyPool:
    def __init__(self, *a, **kw):
        pass


psycopg_pool.ConnectionPool = _DummyPool  # type: ignore[assignment,misc]

from services import pg_service  # noqa: E402

pg_service.get_pool = lambda: None  # type: ignore[assignment]
pg_service.query_one = lambda *a, **kw: None  # type: ignore[assignment]
pg_service.query = lambda *a, **kw: []  # type: ignore[assignment]
pg_service.execute = lambda *a, **kw: 0  # type: ignore[assignment]

import auth  # noqa: E402
from routers import admin as admin_router  # noqa: E402
from routers import chat as chat_router  # noqa: E402
from services import qa_audit_service  # noqa: E402


def test_submit_qa_feedback_one_shot_and_ownership():
    with patch.object(qa_audit_service, "pg_service") as mock_pg:
        mock_pg.query_one.return_value = None
        assert qa_audit_service.submit_qa_feedback(99, "u1", "up")["status"] == "not_found"

        mock_pg.query_one.return_value = {"id": 1, "user_id": "u2", "feedback": None}
        assert qa_audit_service.submit_qa_feedback(1, "u1", "up")["status"] == "forbidden"

        mock_pg.query_one.return_value = {"id": 1, "user_id": "u1", "feedback": "up"}
        assert qa_audit_service.submit_qa_feedback(1, "u1", "down")["status"] == "already_set"

        now = datetime.now(timezone.utc)
        mock_pg.query_one.side_effect = [
            {"id": 1, "user_id": "u1", "feedback": None},
            {"id": 1, "feedback": "down", "feedback_at": now},
        ]
        res = qa_audit_service.submit_qa_feedback(1, "u1", "down")
        assert res["status"] == "ok"
        assert res["row"]["feedback"] == "down"


def test_feedback_endpoint_status_codes():
    user = {"id": "u1", "username": "alice", "role": "pengguna"}

    async def _inline_threadpool(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    with patch.object(chat_router, "run_in_threadpool", side_effect=_inline_threadpool), \
         patch.object(qa_audit_service, "submit_qa_feedback") as mock_submit:
        now = datetime.now(timezone.utc)
        mock_submit.return_value = {
            "status": "ok",
            "row": {"id": 10, "feedback": "up", "feedback_at": now},
        }
        res = asyncio.run(
            chat_router.submit_ai_audit_feedback(
                10, chat_router.QaFeedbackRequest(feedback="up"), current_user=user
            )
        )
        assert res["feedback"] == "up"
        assert res["id"] == 10

        mock_submit.return_value = {"status": "already_set", "row": {"id": 10}}
        with pytest.raises(HTTPException) as exc_409:
            asyncio.run(
                chat_router.submit_ai_audit_feedback(
                    10, chat_router.QaFeedbackRequest(feedback="down"), current_user=user
                )
            )
        assert exc_409.value.status_code == 409

        mock_submit.return_value = {"status": "forbidden", "row": None}
        with pytest.raises(HTTPException) as exc_403:
            asyncio.run(
                chat_router.submit_ai_audit_feedback(
                    10, chat_router.QaFeedbackRequest(feedback="up"), current_user=user
                )
            )
        assert exc_403.value.status_code == 403

        with pytest.raises(HTTPException) as exc_400:
            asyncio.run(
                chat_router.submit_ai_audit_feedback(
                    10, chat_router.QaFeedbackRequest(feedback="maybe"), current_user=user
                )
            )
        assert exc_400.value.status_code == 400


def test_admin_qa_audit_strictly_admin_only():
    # Verify exact-role guard rejects sekretaris perusahaan, insinyur ti, pengguna
    guard = auth.require_exact_role("admin")
    for denied_role in ("sekretaris perusahaan", "insinyur ti", "pengguna"):
        with pytest.raises(HTTPException) as exc_403:
            guard(current_user={"id": "u", "username": "u", "role": denied_role})
        assert exc_403.value.status_code == 403

    admin_user = {
        "id": "u-admin",
        "username": "admin",
        "role": "admin",
        "company_id": "comp_1",
        "company_slug": "comp-1",
        "company_name": "Comp 1",
    }
    assert guard(current_user=admin_user)["role"] == "admin"

    with patch.object(
        qa_audit_service,
        "query_qa_audit_logs",
        return_value={"logs": [], "total": 0, "page": 1, "page_size": 20, "flow_types": []},
    ) as mock_q:
        res = asyncio.run(
            admin_router.admin_qa_audit_logs(
                search=None,
                user=None,
                flow_type=None,
                feedback="up",
                date_from=None,
                date_to=None,
                page=1,
                page_size=20,
                current_user=admin_user,
            )
        )
        assert res["total"] == 0
        assert mock_q.called

    with patch.object(
        qa_audit_service,
        "export_qa_audit_logs",
        return_value=[{
            "id": 1,
            "created_at": "2026-11-30T10:00:00.000Z",
            "user_id": "u1",
            "username": "alice",
            "flow_type": "chat",
            "session_id": "s1",
            "chat_message_id": 2,
            "workspace_id": None,
            "report_id": None,
            "doc_id": None,
            "question_text": "What is OJK?",
            "answer_text": "OJK is...",
            "sources_json": [],
            "model_name": "llama-4",
            "tokens_used": 100,
            "latency_ms": 500,
            "feedback": "up",
            "feedback_at": "2026-11-30T10:01:00.000Z",
        }],
    ):
        r_csv = asyncio.run(
            admin_router.admin_qa_audit_export(
                fmt="csv",
                search=None,
                user=None,
                flow_type=None,
                feedback=None,
                date_from=None,
                date_to=None,
                current_user=admin_user,
            )
        )
        assert r_csv.media_type.startswith("text/csv")
        assert "What is OJK?" in r_csv.body.decode("utf-8")

        r_json = asyncio.run(
            admin_router.admin_qa_audit_export(
                fmt="json",
                search=None,
                user=None,
                flow_type=None,
                feedback=None,
                date_from=None,
                date_to=None,
                current_user=admin_user,
            )
        )
        assert r_json.media_type.startswith("application/json")
        assert "What is OJK?" in r_json.body.decode("utf-8")
