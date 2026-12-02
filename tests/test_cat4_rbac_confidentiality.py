"""Case 20: RBAC & Data Confidentiality enforcement across all 7 surfaces."""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

os.environ.setdefault("JWT_SECRET", "test-secret-key-cat4")

from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from routers import compliance, knowledge_graph, repository
from services import rag_service, rbac_policy
from services.scraper import reg_search

L1_USER = {"id": "u-l1", "role": "pengguna"}
L3_USER = {"id": "u-l3", "role": "direktur"}
ADMIN_USER = {"id": "u-adm", "role": "admin"}

DOCS = {
    "1": {"id": 1, "klasifikasi": "PUBLIC", "status": "Berlaku", "judul": "Doc Public", "nomor": "PUB-1"},
    "2": {"id": 2, "klasifikasi": "INTERNAL", "status": "Berlaku", "judul": "Doc Internal", "nomor": "INT-1"},
    "3": {"id": 3, "klasifikasi": "CONFIDENTIAL", "status": "Berlaku", "judul": "Doc Secret", "nomor": "CONF-1"},
}


def test_rbac_policy_classification_matrix_and_fail_closed():
    assert rbac_policy.can_access_regulation(L1_USER, DOCS["1"]) is True
    with patch("services.rbac_policy.pg_service.query_one", return_value=None):
        assert rbac_policy.can_access_regulation(L1_USER, DOCS["2"]) is False
        assert rbac_policy.can_access_regulation(L1_USER, DOCS["3"]) is False
        assert rbac_policy.can_access_regulation(L3_USER, DOCS["3"]) is True
        assert rbac_policy.can_access_regulation(ADMIN_USER, DOCS["1"]) is False
        assert rbac_policy.can_access_regulation(L3_USER, {"id": 99, "klasifikasi": None, "status": "Berlaku"}) is False

    # Fail-closed on DB error during grant lookup
    with patch("services.rbac_policy.pg_service.query_one", side_effect=RuntimeError("db down")):
        assert rbac_policy.can_access_regulation(L1_USER, DOCS["3"]) is False


def test_rag_retrieve_contexts_fails_closed_on_db_error():
    with patch("services.rag_service.pg_service.query", side_effect=RuntimeError("db error")):
        res = rag_service.retrieve_contexts("rahasia", L1_USER, hybrid_cag=False)
    assert res == []


def test_search_catalog_filters_by_rbac():
    with patch("services.scraper.reg_search.pg_service.query", return_value=[{"id": 1, "canonical_key": "k1", "jenis": "POJK", "nomor": "1", "tahun": 2024, "title": "Pub", "legal_status": "berlaku", "sektor": "Umum", "source_portals": [], "source_urls": {}, "has_chunks": True}]):
        res_l1 = reg_search.search_regulations_catalog("POJK", current_user=L1_USER)
        assert len(res_l1) == 1
    assert reg_search.search_regulations_catalog("POJK", current_user=ADMIN_USER) == []


def test_endpoints_enforce_rbac_for_l1_user():
    app = FastAPI()
    app.include_router(repository.router)
    app.include_router(compliance.router)
    app.include_router(knowledge_graph.router)
    app.dependency_overrides[auth.get_current_user] = lambda: L1_USER

    client = TestClient(app)

    # 1. /api/analyze & /api/analyze-pasals -> 403 for CONFIDENTIAL doc
    with (
        patch("routers.compliance.pg_service.query", return_value=[DOCS["3"]]),
        patch("services.rbac_policy.pg_service.query_one", return_value=None),
    ):
        r1 = client.post("/api/analyze", json={"reg_id": "3", "nomor": "CONF-1", "judul": "Doc Secret"})
        r2 = client.post("/api/analyze-pasals", json={"reg_id": "3", "nomor": "CONF-1", "judul": "Doc Secret"})
        assert r1.status_code == 403
        assert r2.status_code == 403

    # 2. /api/workspaces/{id}/references/import -> 403 for CONFIDENTIAL doc
    with (
        patch("routers.repository.pg_service.query_one", side_effect=[DOCS["3"], None]),
    ):
        r3 = client.post("/api/workspaces/rep-1/references/import", json={"mode": "catalog", "regulation_id": "3"})
        assert r3.status_code == 403

    # 3. /api/pdf/{filename} -> 403 for CONFIDENTIAL doc
    with (
        patch("routers.repository.pg_service.query", return_value=[DOCS["3"]]),
        patch("services.rbac_policy.pg_service.query_one", return_value=None),
    ):
        r4 = client.get("/api/pdf/secret.pdf")
        assert r4.status_code == 403

    # 4. /api/knowledge-graph/analyze-scenario -> filters out CONFIDENTIAL nodes
    kg_nodes = [
        {"id": "n-pub", "label": "Public Reg", "doc_id": "1"},
        {"id": "n-sec", "label": "Secret Reg", "doc_id": "3"},
    ]
    captured_prompts = []

    def fake_call_llm(messages, **kwargs):
        captured_prompts.append(messages[1]["content"])
        return '["n-pub"]'

    with (
        patch("routers.knowledge_graph.pg_service.query", return_value=kg_nodes),
        patch("services.rbac_policy.filter_regulation_ids", return_value={"1"}),
        patch("routers.knowledge_graph.call_llm", side_effect=fake_call_llm),
        patch("services.qa_audit_service.record_qa_audit", return_value=1),
    ):
        r5 = client.post("/api/knowledge-graph/analyze-scenario", json={"scenario": "cek risiko"})
        assert r5.status_code == 200
        assert "Public Reg" in captured_prompts[0]
        assert "Secret Reg" not in captured_prompts[0]
