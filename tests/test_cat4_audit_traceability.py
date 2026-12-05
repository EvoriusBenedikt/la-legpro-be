"""Case 22: Audit Trail & Traceability bundle/export tests."""
from __future__ import annotations

import os
import sys
from unittest.mock import patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

os.environ.setdefault("JWT_SECRET", "test-secret-key-cat4")

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from routers import admin, editor


def test_editor_version_and_comment_emit_audit_logs():
    app = FastAPI()
    app.include_router(editor.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "u-1", "username": "legal1", "role": "manajer"}
    client = TestClient(app)

    with (
        patch("routers.editor._ensure_editor_tables"),
        patch("routers.editor.verify_report_access", return_value={"collab_role": "owner", "color_index": 0}),
        patch("routers.editor.pg_service.query_one", return_value={"next_ver": 2, "display_name": "Legal 1", "avatar_color_index": 0}),
        patch("routers.editor.pg_service.execute"),
        patch("services.db_service.log_audit") as mock_audit,
    ):
        r1 = client.post("/api/contracts/rep-1/editor/versions", json={"content_html": "<p>v2</p>", "title": "Rev 2"})
        assert r1.status_code == 200
        assert any(c.kwargs.get("action_type") == "DRAFT_VERSION_CREATED" for c in mock_audit.call_args_list)

    with (
        patch("routers.editor._ensure_editor_tables"),
        patch("routers.editor.verify_report_access", return_value={"collab_role": "owner", "color_index": 0}),
        patch("routers.editor.pg_service.execute_returning", return_value=[{
            "id": "cmt-1", "report_id": "rep-1", "user_id": "u-1", "author_name": "Legal 1",
            "selected_text": "Pasal 1", "comment_text": "Perlu revisi", "replies_json": "[]",
            "resolved": True, "created_at": "2026-12-02T00:00:00Z", "updated_at": "2026-12-02T00:01:00Z",
        }]),
        patch("routers.editor.doc_notifications.notify_collaborators"),
        patch("services.db_service.log_audit") as mock_audit,
    ):
        r2 = client.patch("/api/contracts/rep-1/editor/comments/cmt-1/resolve", json={"resolved": True})
        assert r2.status_code == 200
        assert any(c.kwargs.get("action_type") == "REVIEW_COMMENT_RESOLVED" for c in mock_audit.call_args_list)


def test_traceability_endpoint_and_export_rbac():
    app = FastAPI()
    app.include_router(admin.router)

    # Non-authorized role -> 403
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "u-1", "role": "pengguna"}
    client = TestClient(app)
    assert client.get("/api/admin/traceability/rep-1").status_code == 403

    # Authorized admin -> 200 JSON + CSV
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": "adm-1",
        "role": "admin",
        "company_id": "comp_1",
        "company_slug": "comp-1",
        "company_name": "Comp 1",
    }

    def fake_query(sql, params=None):
        if "ai_qa_audit_logs" in sql:
            return [{
                "id": 1, "created_at": "2026-12-02T00:00:00Z", "user_id": "u-1",
                "username_snapshot": "legal1", "flow_type": "chat",
                "question_text": "Apa batas SLA?", "answer_text": "24 jam",
                "sources_json": [{"doc_id": "10", "version_label": "v2.0", "effective_date": "2026-01-01"}],
                "model_name": "llama", "tokens_used": 100, "latency_ms": 200, "feedback": "up",
            }]
        if "document_editor_versions" in sql:
            return [{"id": "ver-1", "version_number": 1, "title": "Initial", "author_name": "legal1", "created_at": "2026-12-02T00:00:00Z"}]
        if "document_editor_comments" in sql:
            return [{"id": "cmt-1", "author_name": "legal1", "selected_text": "Pasal 1", "comment_text": "OK", "resolved": True, "created_at": "2026-12-02T00:00:00Z", "updated_at": "2026-12-02T00:00:00Z"}]
        if "audit_logs" in sql:
            return [{"id": 5, "timestamp": "2026-12-02T00:00:00Z", "user_id": "u-1", "action_type": "DRAFT_VERSION_CREATED", "resource_id": "rep-1", "details": "v1"}]
        return []

    with (
        patch("routers.admin.pg_service.query_one", return_value={"company_id": "comp_1"}),
        patch("routers.admin.pg_service.query", side_effect=fake_query),
    ):
        r_json = client.get("/api/admin/traceability/rep-1")
        assert r_json.status_code == 200
        body = r_json.json()
        assert len(body["qa_turns"]) == 1
        assert body["qa_turns"][0]["sources_json"][0]["version_label"] == "v2.0"
        assert len(body["draft_versions"]) == 1
        assert len(body["comments"]) == 1
        assert len(body["audit_events"]) == 1

        r_csv = client.get("/api/admin/traceability/rep-1/export?format=csv")
        assert r_csv.status_code == 200
        assert "text/csv" in r_csv.headers["content-type"]
        assert "qa_turn" in r_csv.text
        assert "draft_version" in r_csv.text
