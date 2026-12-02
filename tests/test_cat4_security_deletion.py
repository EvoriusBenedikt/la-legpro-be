"""Case 24: TLS verification, egress allowlist, complete workspace purge, and security posture tests."""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

API_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "api")
if API_DIR not in sys.path:
    sys.path.insert(0, API_DIR)

os.environ.setdefault("JWT_SECRET", "test-secret-key-cat4")

import auth
import history
from routers import admin
from services import llm_client


def test_llm_tls_verify_defaults_true_and_egress_allowlist(monkeypatch):
    monkeypatch.delenv("LLM_TLS_VERIFY", raising=False)
    monkeypatch.delenv("LLM_CA_BUNDLE", raising=False)
    llm_client.reset_llm_session()
    sess = llm_client.get_llm_session()
    assert sess.verify is True

    monkeypatch.setenv("LLM_ALLOWED_HOSTS", "internal-llm.bank.local")
    llm_client._validate_egress_url("https://internal-llm.bank.local/v1/chat/completions")
    with patch("services.db_service.log_audit"):
        with pytest.raises(HTTPException) as exc:
            llm_client._validate_egress_url("https://evil.example.com/v1/chat/completions")
        assert exc.value.status_code == 403


def test_delete_compliance_report_purges_chunks_refs_drafts_and_files(tmp_path):
    app = FastAPI()
    app.include_router(history.router, prefix="/api")
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "u-1", "role": "manajer"}
    client = TestClient(app)

    contract_file = tmp_path / "rep-99_contract.pdf"
    contract_file.write_bytes(b"%PDF-1.4 dummy")
    ref_file = tmp_path / "ref_1.pdf"
    ref_file.write_bytes(b"%PDF-1.4 ref")

    executed_sqls: list[str] = []

    class FakeConn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def transaction(self):
            return self
        def execute(self, sql, params=None):
            executed_sqls.append(sql)
            res = MagicMock()
            if "FROM workspace_references" in sql:
                res.fetchall.return_value = [{"upload_id": "u1", "local_path": str(ref_file)}]
            elif "DELETE FROM chunks" in sql:
                res.rowcount = 4
            else:
                res.rowcount = 1
            return res

    with (
        patch("history.pg_service.query_one", return_value={"id": "rep-99", "filename": "contract.pdf", "notebook_id": None, "company_name": "PT Uji"}),
        patch("history.pg_service.get_conn", return_value=FakeConn()),
        patch("history._contract_file_path", return_value=str(contract_file)),
        patch("services.db_service.log_audit") as mock_audit,
    ):
        resp = client.delete("/api/compliance-history/rep-99")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "deleted"
    assert body["purged_chunks"] == 4
    assert body["purged_files"] == 2
    assert not contract_file.exists()
    assert not ref_file.exists()
    assert any("DELETE FROM chunks" in s for s in executed_sqls)
    assert any("DELETE FROM workspace_references" in s for s in executed_sqls)
    assert any("DELETE FROM document_editor_versions" in s for s in executed_sqls)
    assert any("DELETE FROM document_editor_drafts" in s for s in executed_sqls)
    assert mock_audit.call_args.kwargs["action_type"] == "PURGE_WORKSPACE_DATA"


def test_security_posture_returns_flags_without_secrets():
    app = FastAPI()
    app.include_router(admin.router)
    app.dependency_overrides[auth.get_current_user] = lambda: {"id": "adm-1", "role": "admin"}
    client = TestClient(app)

    resp = client.get("/api/admin/security-posture")
    assert resp.status_code == 200
    data = resp.json()
    assert "tls_verify_enabled" in data
    assert "egress_allowlist_configured" in data
    assert "no_training_mode" in data
    assert "retention_days" in data
    assert "API_KEY" not in str(data)
