"""Case 19: KB Versioning & Lifecycle isolation tests (synthetic mocked PG)."""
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

from routers import repository
from services import rag_service


def test_operational_vs_historical_retrieval_excludes_drafts():
    user = {"id": "u-mgr", "role": "manajer"}
    regs = [
        {"id": 101, "klasifikasi": "Umum", "version_label": "v1.0", "approval_status": "tidak_berlaku", "effective_date": None},
        {"id": 102, "klasifikasi": "Umum", "version_label": "v2.0", "approval_status": "disahkan", "effective_date": None},
        {"id": 103, "klasifikasi": "Umum", "version_label": "v3.0-draft", "approval_status": "draft", "effective_date": None},
    ]
    all_chunks = [
        {
            "id": "c-v1", "doc_id": "101", "text": "SOP v1 lama", "window_context": "SOP v1 lama",
            "jenis": "SOP", "nomor": "SOP-1", "sektor": "Internal", "judul": "SOP Keamanan",
            "pasal_number": "Pasal 1", "page_start": 1, "page_end": 1, "section_path": "BAB I",
            "version_label": "v1.0", "approval_status": "tidak_berlaku", "is_active_law": False,
        },
        {
            "id": "c-v2", "doc_id": "102", "text": "SOP v2 aktif", "window_context": "SOP v2 aktif",
            "jenis": "SOP", "nomor": "SOP-2", "sektor": "Internal", "judul": "SOP Keamanan",
            "pasal_number": "Pasal 1", "page_start": 1, "page_end": 1, "section_path": "BAB I",
            "version_label": "v2.0", "approval_status": "disahkan", "is_active_law": True,
        },
        {
            "id": "c-v3", "doc_id": "103", "text": "SOP v3 draft rahasia", "window_context": "SOP v3 draft",
            "jenis": "SOP", "nomor": "SOP-3", "sektor": "Internal", "judul": "SOP Keamanan",
            "pasal_number": "Pasal 1", "page_start": 1, "page_end": 1, "section_path": "BAB I",
            "version_label": "v3.0-draft", "approval_status": "draft", "is_active_law": False,
        },
    ]

    def fake_query(sql, params=None):
        if "FROM access_grants" in sql:
            return []
        if "FROM regulations" in sql:
            return regs
        if "FROM chunks c" in sql:
            # Simulate SQL filter on sparse query
            if "approval_status, 'disahkan') = 'disahkan'" in sql:
                return [c for c in all_chunks if c["is_active_law"] and c["approval_status"] == "disahkan"]
            return [c for c in all_chunks if c["approval_status"] in ("disahkan", "tidak_berlaku", "dicabut")]
        return []

    class FakeConn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, params=None):
            res = MagicMock()
            if "FROM chunks" in sql:
                if "approval_status, 'disahkan') = 'disahkan'" in sql:
                    rows = [c for c in all_chunks if c["is_active_law"] and c["approval_status"] == "disahkan"]
                else:
                    rows = [c for c in all_chunks if c["approval_status"] in ("disahkan", "tidak_berlaku", "dicabut")]
                res.fetchall.return_value = rows
            else:
                res.fetchall.return_value = []
            return res

    with (
        patch("services.rag_service.pg_service.query", side_effect=fake_query),
        patch("services.rag_service.pg_service.get_conn", return_value=FakeConn()),
        patch("services.rag_service.embed_query", return_value="[0.1, 0.2]"),
        patch("services.rag_service.get_user_exclusions", return_value=set()),
        patch("services.rag_service._retrieve_workspace_references", return_value=[]),
        patch("services.rag_service._attach_filenames"),
        patch("services.rag_service.get_reranker", side_effect=RuntimeError("skip reranker")),
    ):
        op_res = rag_service.retrieve_contexts("SOP Keamanan", user, hybrid_cag=False, include_historical=False)
        op_ids = {r["doc_id"] for r in op_res}
        assert op_ids == {"102"}, f"Operational mode must return only v2, got {op_ids}"

        hist_res = rag_service.retrieve_contexts("bandingkan dengan SOP versi 1", user, hybrid_cag=False, include_historical=True)
        hist_ids = {r["doc_id"] for r in hist_res}
        assert hist_ids == {"101", "102"}, f"Historical mode must return v1 & v2 but never draft, got {hist_ids}"
        assert any("[ARSIP / VERSI LAMA" in r["text"] for r in hist_res if r["doc_id"] == "101")
        assert any("[BERLAKU" in r["text"] for r in hist_res if r["doc_id"] == "102")


def test_revoke_status_endpoint_syncs_chunks_inactive():
    app = FastAPI()
    app.include_router(repository.router)

    import auth
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "sec-1", "role": "sekretaris perusahaan"}

    executed_sqls: list[tuple[str, tuple]] = []

    class FakeConn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def transaction(self):
            return self
        def execute(self, sql, params=None):
            executed_sqls.append((sql, params or ()))
            return MagicMock()

    with (
        patch("routers.repository.pg_service.query_one", return_value={"id": 102, "document_group_id": "grp-1", "approval_status": "disahkan"}),
        patch("routers.repository.pg_service.get_conn", return_value=FakeConn()),
        patch("services.kb_sync.mark_all_reports_stale"),
        patch("services.db_service.log_audit"),
    ):
        client = TestClient(app)
        resp = client.patch("/api/repository/document/102/status", json={"approval_status": "dicabut"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["approval_status"] == "dicabut"
    assert body["is_active_law"] is False
    assert any("UPDATE chunks SET is_active_law = %s" in s and p[0] is False for s, p in executed_sqls)
