"""Unit and router tests for Task 4: Super Admin Companies API & resolve_admin_tenant."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg import errors as pg_errors

import auth
from services import pg_service, tenant_service


# ── resolve_admin_tenant tests ────────────────────────────────────────────────


def test_company_admin_blocked_from_other_tenant_slug():
    actor = {
        "id": "u1",
        "role": "admin",
        "company_id": "comp_a",
        "company_slug": "acme",
        "company_name": "Acme",
    }
    with pytest.raises(HTTPException) as exc:
        tenant_service.resolve_admin_tenant("lintasarta", actor)
    assert exc.value.status_code == 403
    assert exc.value.detail == "Cross-tenant access denied"


def test_super_admin_can_switch_to_target_slug(monkeypatch):
    monkeypatch.setattr(
        tenant_service.pg_service,
        "query_one",
        lambda sql, params: {
            "id": "comp_b",
            "slug": "lintasarta",
            "name": "Lintasarta",
            "is_active": True,
        },
    )
    actor = {"id": "u0", "role": "super_admin", "company_id": None, "company_slug": None}
    tenant = tenant_service.resolve_admin_tenant("lintasarta", actor)
    assert tenant["id"] == "comp_b"
    assert tenant["slug"] == "lintasarta"
    assert tenant["name"] == "Lintasarta"


def test_super_admin_target_slug_not_found_is_404(monkeypatch):
    seen: list[tuple[str, tuple]] = []

    def fake_query_one(sql, params=None):
        seen.append((sql, params))
        return None

    monkeypatch.setattr(tenant_service.pg_service, "query_one", fake_query_one)
    actor = {"id": "u0", "role": "super_admin", "company_id": None, "company_slug": None}
    with pytest.raises(HTTPException) as exc:
        tenant_service.resolve_admin_tenant("missing-co", actor)
    assert exc.value.status_code == 404
    assert any("LOWER(slug) = LOWER(%s)" in sql for sql, _ in seen)


def test_super_admin_omitted_slug_uses_own_company_or_first_active_fallback(monkeypatch):
    # 1. Uses current_user["company_id"] when present (direct when slug/name present)
    actor_with_company = {
        "id": "u0",
        "role": "super_admin",
        "company_id": "comp_own",
        "company_slug": "own-co",
        "company_name": "Own Co",
    }
    res_own = tenant_service.resolve_admin_tenant(None, actor_with_company)
    assert res_own == {"id": "comp_own", "slug": "own-co", "name": "Own Co"}

    # 2. Uses current_user["company_id"] by querying DB when slug/name omitted on actor dict
    seen: list[str] = []

    def query_by_id(sql, params=None):
        seen.append(sql)
        return {"id": "comp_own", "slug": "own-co", "name": "Own Co", "is_active": True}

    monkeypatch.setattr(tenant_service.pg_service, "query_one", query_by_id)
    res_partial = tenant_service.resolve_admin_tenant(
        None, {"id": "u0", "role": "super_admin", "company_id": "comp_own"}
    )
    assert res_partial == {"id": "comp_own", "slug": "own-co", "name": "Own Co"}
    assert any("WHERE id = %s" in s for s in seen)

    # 3. Falls back to first active company ordered by created_at ASC when company_id is None
    fallback_sqls: list[str] = []

    def query_fallback(sql, params=None):
        fallback_sqls.append(sql)
        return {"id": "comp_first", "slug": "lintasarta", "name": "Lintasarta"}

    monkeypatch.setattr(tenant_service.pg_service, "query_one", query_fallback)
    res_fb = tenant_service.resolve_admin_tenant(
        None, {"id": "u0", "role": "super_admin", "company_id": None, "company_slug": None}
    )
    assert res_fb == {"id": "comp_first", "slug": "lintasarta", "name": "Lintasarta"}
    assert any("is_active = TRUE" in s and "ORDER BY created_at ASC" in s for s in fallback_sqls)

    # 4. 404 when no active company exists
    monkeypatch.setattr(tenant_service.pg_service, "query_one", lambda sql, params=None: None)
    with pytest.raises(HTTPException) as exc:
        tenant_service.resolve_admin_tenant(
            None, {"id": "u0", "role": "super_admin", "company_id": None}
        )
    assert exc.value.status_code == 404


def test_non_super_admin_tenant_rules():
    # Missing company_id -> 403
    with pytest.raises(HTTPException) as exc_none:
        tenant_service.resolve_admin_tenant(
            None, {"id": "u1", "role": "admin", "company_id": None, "company_slug": None}
        )
    assert exc_none.value.status_code == 403

    # Matching slug (case-insensitive) or omitted slug -> returns own tenant
    for role in ("admin", "sekretaris perusahaan"):
        actor = {
            "id": "u1",
            "role": role,
            "company_id": "comp_a",
            "company_slug": "acme",
            "company_name": "Acme Corp",
        }
        assert tenant_service.resolve_admin_tenant(None, actor) == {
            "id": "comp_a",
            "slug": "acme",
            "name": "Acme Corp",
        }
        assert tenant_service.resolve_admin_tenant("ACME", actor) == {
            "id": "comp_a",
            "slug": "acme",
            "name": "Acme Corp",
        }

    # Cross-tenant attempt by sekretaris perusahaan -> 403
    with pytest.raises(HTTPException) as exc_sec:
        tenant_service.resolve_admin_tenant(
            "other",
            {
                "id": "u2",
                "role": "sekretaris perusahaan",
                "company_id": "comp_a",
                "company_slug": "acme",
                "company_name": "Acme Corp",
            },
        )
    assert exc_sec.value.status_code == 403


# ── /api/platform/companies router tests ──────────────────────────────────────


def _build_platform_app(actor: dict | None = None) -> FastAPI:
    from routers import platform_companies

    app = FastAPI()
    app.include_router(platform_companies.router)
    if actor is not None:
        app.dependency_overrides[auth.get_current_user] = lambda: actor
    return app


@pytest.mark.parametrize("role", ["pengguna", "manajer", "direktur", "admin", "sekretaris perusahaan", "insinyur ti"])
def test_platform_companies_rejects_non_super_admin_roles(role):
    app = _build_platform_app({"id": "u1", "username": "actor", "role": role})
    client = TestClient(app)

    assert client.get("/api/platform/companies").status_code == 403
    assert client.post(
        "/api/platform/companies",
        json={"name": "Acme", "slug": "acme", "domains": ["acme.com"]},
    ).status_code == 403
    assert client.patch(
        "/api/platform/companies/comp_1",
        json={"name": "Acme 2"},
    ).status_code == 403


def test_platform_companies_requires_authentication():
    app = _build_platform_app(actor=None)
    client = TestClient(app)
    assert client.get("/api/platform/companies").status_code in (401, 403)
    assert client.post(
        "/api/platform/companies",
        json={"name": "Acme", "slug": "acme", "domains": ["acme.com"]},
    ).status_code in (401, 403)
    assert client.patch("/api/platform/companies/comp_1", json={"name": "X"}).status_code in (401, 403)


def test_list_companies_returns_counts_domains_and_timestamps(monkeypatch):
    from routers import platform_companies

    now = datetime(2026, 12, 5, 10, 0, 0, tzinfo=timezone.utc)
    seen_sql: list[str] = []

    def fake_query(sql, params=None):
        seen_sql.append(sql)
        return [
            {
                "id": "comp_lintasarta",
                "name": "Lintasarta",
                "slug": "lintasarta",
                "domains": ["lintasarta.co.id"],
                "is_active": True,
                "user_count": 12,
                "admin_count": 2,
                "created_at": now,
                "updated_at": now,
            }
        ]

    monkeypatch.setattr(platform_companies.pg_service, "query", fake_query)

    app = _build_platform_app({"id": "u0", "username": "root", "role": "super_admin"})
    client = TestClient(app)
    res = client.get("/api/platform/companies")

    assert res.status_code == 200
    data = res.json()
    assert len(data["companies"]) == 1
    comp = data["companies"][0]
    assert comp["id"] == "comp_lintasarta"
    assert comp["name"] == "Lintasarta"
    assert comp["slug"] == "lintasarta"
    assert comp["domains"] == ["lintasarta.co.id"]
    assert comp["is_active"] is True
    assert comp["user_count"] == 12
    assert comp["admin_count"] == 2
    assert comp["created_at"].startswith("2026-12-05T10:00:00")
    assert any("LEFT JOIN users" in s for s in seen_sql)


def test_create_company_validates_normalizes_and_creates(monkeypatch):
    from routers import platform_companies

    now = datetime(2026, 12, 5, 10, 30, 0, tzinfo=timezone.utc)
    inserted: list[tuple[str, tuple]] = []
    audits: list[tuple] = []

    monkeypatch.setattr(platform_companies.pg_service, "query_one", lambda sql, params=None: None)

    def fake_execute_returning(sql, params=None):
        inserted.append((sql, params))
        cid, name, slug, domains, is_active = params
        return [
            {
                "id": cid,
                "name": name,
                "slug": slug,
                "domains": domains,
                "is_active": is_active,
                "created_at": now,
                "updated_at": now,
            }
        ]

    monkeypatch.setattr(platform_companies.pg_service, "execute_returning", fake_execute_returning)
    monkeypatch.setattr(platform_companies, "log_audit", lambda *args, **kwargs: audits.append(args))

    app = _build_platform_app({"id": "u0", "username": "root", "role": "super_admin"})
    client = TestClient(app)

    res = client.post(
        "/api/platform/companies",
        json={
            "name": "  Acme Indonesia  ",
            "slug": "acme-id",
            "domains": [" Acme.CO.ID ", "acme.com", "ACME.CO.ID"],
        },
    )
    assert res.status_code == 200
    body = res.json()
    comp = body["company"]
    assert comp["name"] == "Acme Indonesia"
    assert comp["slug"] == "acme-id"
    assert comp["domains"] == ["acme.co.id", "acme.com"]
    assert comp["is_active"] is True
    assert comp["user_count"] == 0
    assert comp["admin_count"] == 0
    assert len(inserted) == 1
    assert len(audits) == 1
    assert audits[0][1] == "CREATE_COMPANY"


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"name": "Acme", "slug": "Acme", "domains": ["acme.com"]},
        {"name": "Acme", "slug": "acme_corp", "domains": ["acme.com"]},
        {"name": "Acme", "slug": "acme corp", "domains": ["acme.com"]},
        {"name": "Acme", "slug": "", "domains": ["acme.com"]},
        {"name": "Acme", "slug": "acme\n", "domains": ["acme.com"]},
        {"name": "   ", "slug": "acme", "domains": ["acme.com"]},
        {"name": "Acme", "slug": "acme", "domains": ["user@acme.com"]},
        {"name": "Acme", "slug": "acme", "domains": ["bad domain"]},
        {"name": "Acme", "slug": "acme", "domains": [""]},
    ],
)
def test_create_company_rejects_invalid_slug_name_or_domains(bad_payload):
    app = _build_platform_app({"id": "u0", "username": "root", "role": "super_admin"})
    client = TestClient(app)
    res = client.post("/api/platform/companies", json=bad_payload)
    assert res.status_code == 422


def test_create_company_rejects_duplicate_slug_with_400(monkeypatch):
    from routers import platform_companies

    app = _build_platform_app({"id": "u0", "username": "root", "role": "super_admin"})
    client = TestClient(app)

    # 1. Caught via pre-check
    monkeypatch.setattr(
        platform_companies.pg_service,
        "query_one",
        lambda sql, params=None: {"id": "comp_existing"},
    )
    res1 = client.post(
        "/api/platform/companies",
        json={"name": "Lintasarta", "slug": "lintasarta", "domains": ["lintasarta.co.id"]},
    )
    assert res1.status_code == 400

    # 2. Caught via UniqueViolation race condition
    monkeypatch.setattr(platform_companies.pg_service, "query_one", lambda sql, params=None: None)

    def raise_unique(sql, params=None):
        raise pg_errors.UniqueViolation("duplicate key value violates unique constraint")

    monkeypatch.setattr(platform_companies.pg_service, "execute_returning", raise_unique)
    res2 = client.post(
        "/api/platform/companies",
        json={"name": "Lintasarta", "slug": "lintasarta", "domains": ["lintasarta.co.id"]},
    )
    assert res2.status_code == 400


def test_update_company_updates_fields_and_returns_404_when_missing(monkeypatch):
    from routers import platform_companies

    now = datetime(2026, 12, 5, 11, 0, 0, tzinfo=timezone.utc)
    audits: list[tuple] = []
    monkeypatch.setattr(platform_companies, "log_audit", lambda *args, **kwargs: audits.append(args))

    app = _build_platform_app({"id": "u0", "username": "root", "role": "super_admin"})
    client = TestClient(app)

    # 1. Missing company -> 404
    monkeypatch.setattr(platform_companies.pg_service, "query_one", lambda sql, params=None: None)
    r_missing = client.patch("/api/platform/companies/comp_missing", json={"name": "New Name"})
    assert r_missing.status_code == 404

    # 2. Existing company -> updates name, domains, is_active
    existing_row = {
        "id": "comp_1",
        "name": "Old Name",
        "slug": "acme",
        "domains": ["acme.com"],
        "is_active": True,
        "created_at": now,
        "updated_at": now,
    }
    monkeypatch.setattr(platform_companies.pg_service, "query_one", lambda sql, params=None: existing_row)

    updated_calls: list[tuple[str, tuple]] = []

    def fake_execute_returning(sql, params=None):
        updated_calls.append((sql, params))
        return [
            {
                "id": "comp_1",
                "name": "Acme Updated",
                "slug": "acme",
                "domains": ["acme.co.id", "acme.id"],
                "is_active": False,
                "created_at": now,
                "updated_at": now,
            }
        ]

    monkeypatch.setattr(platform_companies.pg_service, "execute_returning", fake_execute_returning)

    r_ok = client.patch(
        "/api/platform/companies/comp_1",
        json={
            "name": "  Acme Updated  ",
            "domains": ["Acme.CO.ID", "acme.id"],
            "is_active": False,
        },
    )
    assert r_ok.status_code == 200
    comp = r_ok.json()["company"]
    assert comp["name"] == "Acme Updated"
    assert comp["domains"] == ["acme.co.id", "acme.id"]
    assert comp["is_active"] is False
    assert len(updated_calls) == 1
    assert "updated_at = NOW()" in updated_calls[0][0]
    assert len(audits) == 1
    assert audits[0][1] == "UPDATE_COMPANY"

    # 3. Empty patch body returns existing company without DB write
    r_noop = client.patch("/api/platform/companies/comp_1", json={})
    assert r_noop.status_code == 200
    assert r_noop.json()["company"]["id"] == "comp_1"
    assert len(updated_calls) == 1

    # 4. Whitespace-only name rejected
    r_bad = client.patch("/api/platform/companies/comp_1", json={"name": "   "})
    assert r_bad.status_code == 422


def test_main_app_mounts_platform_companies_router():
    import ast
    from pathlib import Path
    from routers import platform_companies

    main_path = Path(__file__).resolve().parents[1] / "api" / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"))

    imported_platform = any(
        isinstance(node, ast.ImportFrom)
        and node.module == "routers"
        and any(alias.name == "platform_companies" for alias in node.names)
        for node in ast.walk(tree)
    )
    included_router = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "include_router"
        and len(node.args) >= 1
        and isinstance(node.args[0], ast.Attribute)
        and isinstance(node.args[0].value, ast.Name)
        and node.args[0].value.id == "platform_companies"
        and node.args[0].attr == "router"
        for node in ast.walk(tree)
    )
    assert imported_platform
    assert included_router

    paths = {getattr(route, "path", None) for route in platform_companies.router.routes}
    assert "/api/platform/companies" in paths
    assert "/api/platform/companies/{company_id}" in paths
