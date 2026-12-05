"""Unit tests for Task 3: email domain auto-matching and tenant auth payloads."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services import tenant_service


def test_resolve_company_for_email_matches_corporate_domain(monkeypatch):
    monkeypatch.setattr(
        tenant_service.pg_service,
        "query_one",
        lambda sql, params: {"id": "comp_1", "name": "Acme", "slug": "acme", "is_active": True},
    )
    res = tenant_service.resolve_company_for_email("alice@acme.co.id")
    assert res["id"] == "comp_1"
    assert res["slug"] == "acme"
    assert res["name"] == "Acme"


def test_resolve_company_for_email_allows_personal_domain_as_none(monkeypatch):
    monkeypatch.setattr(tenant_service.pg_service, "query_one", lambda sql, params: None)
    assert tenant_service.resolve_company_for_email("bob@gmail.com") is None


def test_resolve_company_for_email_rejects_unknown_corporate_domain(monkeypatch):
    monkeypatch.setattr(tenant_service.pg_service, "query_one", lambda sql, params: None)
    with pytest.raises(HTTPException) as exc:
        tenant_service.resolve_company_for_email("eve@unknowncorp.co.id")
    assert exc.value.status_code == 403
    assert exc.value.detail == "Email domain is not registered to any company."


def test_personal_email_domains_contains_expected_set():
    expected = frozenset(
        {
            "gmail.com",
            "yahoo.com",
            "yahoo.co.id",
            "outlook.com",
            "hotmail.com",
            "icloud.com",
            "live.com",
        }
    )
    assert tenant_service.PERSONAL_EMAIL_DOMAINS == expected


def test_resolve_company_for_email_lowercases_domain_and_allows_all_personal(monkeypatch):
    seen: list[tuple[str, tuple]] = []

    def fake_query_one(sql, params):
        seen.append((sql, params))
        return None

    monkeypatch.setattr(tenant_service.pg_service, "query_one", fake_query_one)
    for dom in sorted(tenant_service.PERSONAL_EMAIL_DOMAINS):
        assert tenant_service.resolve_company_for_email(f"User@{dom.upper()}") is None

    assert len(seen) == len(tenant_service.PERSONAL_EMAIL_DOMAINS)
    for sql, params in seen:
        assert "is_active = TRUE" in sql
        assert "unnest(domains)" in sql
        assert params[0] == params[0].lower()


def test_register_corporate_personal_and_unknown_domains(monkeypatch):
    import auth

    app = FastAPI()
    app.include_router(auth.router, prefix="/api/auth")
    client = TestClient(app, client=("10.0.0.2", 50000))

    executed: list[tuple[str, tuple]] = []

    def fake_query_one(sql, params=None):
        if "FROM companies" in sql:
            if params and params[0] == "lintasarta.co.id":
                return {
                    "id": "comp_lintasarta",
                    "name": "Lintasarta",
                    "slug": "lintasarta",
                    "is_active": True,
                }
            return None
        return None

    def fake_execute(sql, params=None):
        executed.append((sql, params))
        return 1

    monkeypatch.setattr(auth.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(tenant_service.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(auth.pg_service, "execute", fake_execute)
    monkeypatch.setattr(auth, "log_audit", lambda *a, **kw: None)

    # 1. Corporate domain -> matches company, forces role=pengguna even if role="admin" passed
    r_corp = client.post(
        "/api/auth/register",
        json={
            "username": "alice_la",
            "email": "Alice@Lintasarta.co.id",
            "password": "Str0ng!Passw0rd",
            "role": "admin",
        },
    )
    assert r_corp.status_code == 200
    body_corp = r_corp.json()
    assert body_corp["user"]["role"] == "pengguna"
    assert body_corp["user"]["company_id"] == "comp_lintasarta"
    assert body_corp["user"]["company_slug"] == "lintasarta"
    assert body_corp["user"]["company_name"] == "Lintasarta"
    insert_sql, insert_params = next((s, p) for s, p in executed if s.startswith("INSERT INTO users"))
    assert "company_id" in insert_sql
    assert "pengguna" in insert_params
    assert "comp_lintasarta" in insert_params

    # 2. Personal domain -> company_id=None, role=pengguna
    executed.clear()
    r_pers = client.post(
        "/api/auth/register",
        json={
            "username": "bob_gmail",
            "email": "bob@gmail.com",
            "password": "Str0ng!Passw0rd",
        },
    )
    assert r_pers.status_code == 200
    body_pers = r_pers.json()
    assert body_pers["user"]["role"] == "pengguna"
    assert body_pers["user"]["company_id"] is None
    assert body_pers["user"]["company_slug"] is None
    assert body_pers["user"]["company_name"] is None

    # 3. Unknown corporate domain -> 403
    executed.clear()
    r_unk = client.post(
        "/api/auth/register",
        json={
            "username": "eve_unk",
            "email": "eve@unknowncorp.co.id",
            "password": "Str0ng!Passw0rd",
        },
    )
    assert r_unk.status_code == 403
    assert not any(s.startswith("INSERT INTO users") for s, _ in executed)


def test_login_and_me_return_company_fields(monkeypatch):
    import auth

    app = FastAPI()
    app.include_router(auth.router, prefix="/api/auth")
    client = TestClient(app, client=("10.0.0.2", 50000))

    pw_hash = auth.get_password_hash("Str0ng!Passw0rd")
    seen_sqls: list[str] = []

    def fake_query_one(sql, params=None):
        seen_sqls.append(sql)
        if "FROM users u" in sql and "LEFT JOIN companies c" in sql:
            return {
                "id": "u-1",
                "username": "alice",
                "password_hash": pw_hash,
                "email": "alice@lintasarta.co.id",
                "role": "manajer",
                "is_active": True,
                "token_version": 0,
                "company_id": "comp_lintasarta",
                "company_slug": "lintasarta",
                "company_name": "Lintasarta",
                "is_locked": False,
                "retry_after": 1,
            }
        return None

    monkeypatch.setattr(auth.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(auth.pg_service, "execute", lambda *a, **kw: 1)
    monkeypatch.setattr(auth, "log_audit", lambda *a, **kw: None)
    monkeypatch.setattr(auth, "_housekeeping", lambda: None)

    r_login = client.post("/api/auth/login", json={"username": "alice", "password": "Str0ng!Passw0rd"})
    assert r_login.status_code == 200
    login_data = r_login.json()
    assert login_data["user"]["company_id"] == "comp_lintasarta"
    assert login_data["user"]["company_slug"] == "lintasarta"
    assert login_data["user"]["company_name"] == "Lintasarta"

    token = login_data["access_token"]
    r_me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert r_me.status_code == 200
    me_data = r_me.json()
    assert me_data["company_id"] == "comp_lintasarta"
    assert me_data["company_slug"] == "lintasarta"
    assert me_data["company_name"] == "Lintasarta"
    assert any("LEFT JOIN companies c ON c.id = u.company_id" in s for s in seen_sqls)


def test_get_current_user_unscoped_returns_none_company_fields(monkeypatch):
    import auth

    def fake_query_one(sql, params=None):
        return {
            "role": "pengguna",
            "is_active": True,
            "token_version": 0,
            "company_id": None,
            "company_slug": None,
            "company_name": None,
        }

    monkeypatch.setattr(auth.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(auth.pg_service, "execute", lambda *a, **kw: 1)

    token = auth.create_access_token({"sub": "u-free", "username": "bob", "email": "bob@gmail.com", "role": "pengguna", "tv": 0})
    fake_req = SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"), headers={})
    fake_creds = SimpleNamespace(credentials=token)

    user_data = asyncio.run(auth.get_current_user(fake_req, fake_creds))
    assert user_data["company_id"] is None
    assert user_data["company_slug"] is None
    assert user_data["company_name"] is None


def test_sso_jit_provisioning_and_lookup_company_resolution(monkeypatch):
    from services import sso_service

    cfg = {
        "allowed_domains": [],
        "role_claim": "groups",
        "role_map": {"Legal-Admins": "admin"},
    }
    executed: list[tuple[str, tuple]] = []

    monkeypatch.setattr(sso_service, "log_audit", lambda *a, **kw: None)
    monkeypatch.setattr(sso_service.pg_service, "execute", lambda sql, params=None: executed.append((sql, params)) or 1)

    # 1. JIT corporate user -> gets company_id & mapped admin role
    def corp_query_one(sql, params=None):
        if "FROM companies" in sql:
            return {"id": "comp_la", "name": "Lintasarta", "slug": "lintasarta", "is_active": True}
        return None

    monkeypatch.setattr(sso_service.pg_service, "query_one", corp_query_one)
    monkeypatch.setattr(tenant_service.pg_service, "query_one", corp_query_one)

    res_corp = sso_service.provision_or_link_sso_user(
        provider="entra",
        sub="sub-1",
        email="admin.sso@lintasarta.co.id",
        email_verified=True,
        display_name="Admin SSO",
        claims={"groups": ["Legal-Admins"]},
        cfg=cfg,
    )
    assert res_corp["user"]["role"] == "admin"
    assert res_corp["user"]["company_id"] == "comp_la"
    assert res_corp["user"]["company_slug"] == "lintasarta"
    assert res_corp["user"]["company_name"] == "Lintasarta"
    jit_sql, jit_params = next((s, p) for s, p in executed if s.startswith("INSERT INTO users"))
    assert "company_id" in jit_sql
    assert "comp_la" in jit_params

    # 2. JIT personal domain -> company_id=None, role forced to pengguna even with Legal-Admins claim
    executed.clear()
    monkeypatch.setattr(sso_service.pg_service, "query_one", lambda sql, params=None: None)
    monkeypatch.setattr(tenant_service.pg_service, "query_one", lambda sql, params=None: None)

    res_pers = sso_service.provision_or_link_sso_user(
        provider="entra",
        sub="sub-2",
        email="personal@gmail.com",
        email_verified=True,
        display_name="Personal User",
        claims={"groups": ["Legal-Admins"]},
        cfg=cfg,
    )
    assert res_pers["user"]["role"] == "pengguna"
    assert res_pers["user"]["company_id"] is None
    assert res_pers["user"]["company_slug"] is None
    assert res_pers["user"]["company_name"] is None

    # 3. JIT unknown corporate domain (when SSO_ALLOWED_DOMAINS is empty) -> 403
    with pytest.raises(HTTPException) as exc:
        sso_service.provision_or_link_sso_user(
            provider="entra",
            sub="sub-3",
            email="eve@unknowncorp.co.id",
            email_verified=True,
            display_name="Eve",
            claims={"groups": []},
            cfg=cfg,
        )
    assert exc.value.status_code == 403

    # 4. Existing SSO user lookup returns joined company fields
    monkeypatch.setattr(
        sso_service.pg_service,
        "query_one",
        lambda sql, params=None: {
            "id": "u-existing",
            "username": "existing",
            "email": "existing@lintasarta.co.id",
            "role": "manajer",
            "is_active": True,
            "token_version": 2,
            "display_name": "Existing User",
            "company_id": "comp_la",
            "company_slug": "lintasarta",
            "company_name": "Lintasarta",
        },
    )
    res_existing = sso_service.provision_or_link_sso_user(
        provider="entra",
        sub="sub-existing",
        email="existing@lintasarta.co.id",
        email_verified=True,
        display_name="Existing User",
        claims={},
        cfg=cfg,
    )
    assert res_existing["user"]["company_id"] == "comp_la"
    assert res_existing["user"]["company_slug"] == "lintasarta"
    assert res_existing["user"]["company_name"] == "Lintasarta"
