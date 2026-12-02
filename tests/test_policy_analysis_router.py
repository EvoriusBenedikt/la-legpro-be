"""Router tests for /api/policy-analysis/* endpoints and FR-24 admin RBAC."""
import os
import sys
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

import auth  # noqa: E402
from routers import policy_analysis  # noqa: E402


def _make_client(role: str = "pengguna", user_id: str = "user-1") -> TestClient:
    app = FastAPI()
    app.include_router(policy_analysis.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": user_id,
        "username": "tester",
        "role": role,
    }
    return TestClient(app)


def test_conflicts_endpoint_returns_structured_result():
    client = _make_client(role="pengguna")
    fake_result = {
        "explicit_conflicts": [{"pair_id": "p1", "prevailing_document": None, "requires_hierarchy_review": True}],
        "semantic_conflicts": [],
        "duplications": [],
        "needs_verification": [],
        "suppressed_false_positives": [],
        "summary": {"documents_analyzed": 2, "explicit_conflicts_count": 1},
        "documents": [{"doc_id": "d1", "title": "SOP A"}, {"doc_id": "d2", "title": "SOP B"}],
    }

    with patch.object(policy_analysis.policy_conflict_service, "analyze_policies", return_value=fake_result), \
         patch.object(policy_analysis.pg_service, "execute", return_value=1), \
         patch.object(policy_analysis, "log_audit"):
        resp = client.post(
            "/api/policy-analysis/conflicts",
            json={
                "documents": [
                    {"doc_id": "d1", "title": "SOP A", "text": "Password 90 hari."},
                    {"doc_id": "d2", "title": "SOP B", "text": "Password 60 hari."},
                ]
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["analysis_type"] == "conflict_duplication"
    assert body["run_id"].startswith("pa_")
    assert len(body["explicit_conflicts"]) == 1


def test_impact_endpoint_returns_structured_result():
    client = _make_client(role="manajer")
    fake_result = {
        "obligations": [{"obligation_id": "OBL-1", "topic": "Aset Informasi"}],
        "impacted_documents": [{"document_title": "SOP Pengamanan Informasi", "impact_type": "direct"}],
        "unaffected_documents": [],
        "dropped_unverified_count": 0,
        "summary": {"impacted_count": 1, "direct_impact_count": 1},
    }

    with patch.object(policy_analysis.policy_impact_service, "run_impact_analysis", return_value=fake_result), \
         patch.object(policy_analysis.pg_service, "execute", return_value=1), \
         patch.object(policy_analysis, "log_audit"):
        resp = client.post(
            "/api/policy-analysis/impact",
            json={
                "prompt_query": "Identifikasi semua SOP yang terdampak oleh perubahan pengelolaan aset informasi.",
                "regulation_title": "POJK 2026",
            },
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["analysis_type"] == "impact_analysis"
    assert body["summary"]["impacted_count"] == 1


def test_runs_list_and_detail():
    client = _make_client(role="pengguna")
    fake_rows = [{"id": "pa_abc123", "report_id": None, "analysis_type": "conflict_duplication", "input_summary": {}, "created_at": "2026-12-02T00:00:00Z"}]
    fake_detail = {**fake_rows[0], "result_json": {"explicit_conflicts": []}}

    with patch.object(policy_analysis.pg_service, "query", return_value=fake_rows):
        resp_list = client.get("/api/policy-analysis/runs")
    assert resp_list.status_code == 200
    assert resp_list.json()["runs"][0]["id"] == "pa_abc123"

    with patch.object(policy_analysis.pg_service, "query_one", return_value=fake_detail):
        resp_get = client.get("/api/policy-analysis/runs/pa_abc123")
    assert resp_get.status_code == 200
    assert resp_get.json()["id"] == "pa_abc123"


def test_fr24_admin_blocked_with_403():
    admin_client = _make_client(role="admin")
    r1 = admin_client.post(
        "/api/policy-analysis/conflicts",
        json={"documents": [{"doc_id": "a", "title": "A"}, {"doc_id": "b", "title": "B"}]},
    )
    r2 = admin_client.post(
        "/api/policy-analysis/impact",
        json={"prompt_query": "Cek dampak SOP"},
    )
    r3 = admin_client.get("/api/policy-analysis/runs")
    r4 = admin_client.get("/api/policy-analysis/runs/pa_123")

    assert r1.status_code == 403
    assert r2.status_code == 403
    assert r3.status_code == 403
    assert r4.status_code == 403
