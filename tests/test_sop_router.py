"""Router integration tests for /api/sop/* (auth, FR-24 admin 403, DOCX upload & export)."""
from __future__ import annotations

import io
import json
import docx
from fastapi import FastAPI
from fastapi.testclient import TestClient

import auth
from routers import sop_studio
from services import pg_service, qa_audit_service, sop_service


def _build_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(sop_studio.router)
    return app


def _make_docx_bytes() -> bytes:
    doc = docx.Document()
    doc.add_heading("BAB I PENDAHULUAN", level=1)
    doc.add_paragraph("[NAMA_SOP]")
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_sop_router_requires_auth():
    app = _build_test_app()
    client = TestClient(app)
    res = client.get("/api/sop/templates")
    assert res.status_code in (401, 403)


def test_sop_router_blocks_admin_fr24():
    app = _build_test_app()
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": "admin-1",
        "username": "sysadmin",
        "role": "admin",
    }
    client = TestClient(app)
    res = client.get("/api/sop/templates")
    assert res.status_code == 403


def test_sop_template_upload_rejects_non_docx_and_accepts_valid_docx(monkeypatch, tmp_path):
    app = _build_test_app()
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": "u-1",
        "username": "legal_user",
        "role": "pengguna",
    }
    monkeypatch.setattr(sop_studio, "SOP_TEMPLATES_DIR", str(tmp_path))
    monkeypatch.setattr(pg_service, "execute", lambda sql, params=None: 1)

    client = TestClient(app)

    bad = client.post(
        "/api/sop/templates/upload",
        data={"title": "Bad"},
        files={"file": ("evil.txt", b"plain text", "text/plain")},
    )
    assert bad.status_code in (400, 415)

    good_bytes = _make_docx_bytes()
    ok = client.post(
        "/api/sop/templates/upload",
        data={"title": "Template Bank v1", "description": "Standar"},
        files={
            "file": (
                "template.docx",
                good_bytes,
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            )
        },
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["title"] == "Template Bank v1"
    assert "[NAMA_SOP]" in body["structure"]["placeholders"]


def test_sop_export_docx_returns_valid_docx_bytes(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": "u-1",
        "username": "legal_user",
        "role": "staf",
    }
    monkeypatch.setattr(
        pg_service,
        "query_one",
        lambda sql, params=None: {
            "id": "run-123",
            "mode": "draft",
            "title": "SOP Keamanan",
            "input_meta_json": {},
            "result_json": {
                "title": "SOP Keamanan",
                "document_number_placeholder": "[NOMOR_DOKUMEN]",
                "draft_markdown": "# SOP Keamanan\n\n## 1. Tujuan\nMelindungi aset bank.",
            },
        },
    )

    client = TestClient(app)
    res = client.post("/api/sop/runs/run-123/export/docx")
    assert res.status_code == 200
    assert (
        res.headers["content-type"]
        == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert res.content.startswith(b"PK\x03\x04")


def test_sop_draft_endpoint_wires_service_and_audit(monkeypatch):
    app = _build_test_app()
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": "u-1",
        "username": "legal_user",
        "role": "manajer",
    }
    monkeypatch.setattr(pg_service, "execute", lambda sql, params=None: 1)
    monkeypatch.setattr(qa_audit_service, "record_qa_audit", lambda **kw: 1)
    monkeypatch.setattr(
        sop_service,
        "generate_sop_draft",
        lambda **kw: {
            "title": "SOP Uji",
            "document_number_placeholder": "[NOMOR_DOKUMEN]",
            "approval_status": "DRAFT_MEMERLUKAN_PERSETUJUAN",
            "auto_approved": False,
            "sections": {},
            "missing_mandatory_sections": [],
            "traceability_matrix": [],
            "sources_used": ["POJK Dummy"],
            "draft_markdown": "# SOP Uji",
            "draft_html": "<div>SOP Uji</div>",
        },
    )

    client = TestClient(app)
    res = client.post("/api/sop/draft", json={"prompt": "Susun SOP Uji"})
    assert res.status_code == 200
    data = res.json()
    assert data["run_id"]
    assert data["approval_status"] == "DRAFT_MEMERLUKAN_PERSETUJUAN"
    assert data["auto_approved"] is False
