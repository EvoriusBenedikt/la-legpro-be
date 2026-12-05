"""Unit and router tests for Task 5: Tenant-scoped admin endpoints & restricted taxonomy/KG rules."""
from __future__ import annotations

import uuid

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import auth
from routers import admin, admin_access_grants, taxonomy
from services import db_service, qa_audit_service, tenant_service


def _admin_app(actor: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(admin.router)
    app.include_router(admin_access_grants.router)
    app.include_router(taxonomy.router, prefix="/api")
    if actor is not None:
        app.dependency_overrides[auth.get_current_user] = lambda: actor
    return app


def _actor(
    role: str = "admin",
    *,
    uid: str = "a1",
    company_id: str | None = "comp_a",
    company_slug: str | None = "acme",
    company_name: str | None = "Acme",
) -> dict:
    return {
        "id": uid,
        "username": f"user_{uid}",
        "role": role,
        "company_id": company_id,
        "company_slug": company_slug,
        "company_name": company_name,
    }


# ── _managed_target & /users* isolation ──────────────────────────────────────


def test_managed_target_rejects_user_from_different_company(monkeypatch):
    seen: list[tuple[str, tuple]] = []

    def fake_query_one(sql, params=None):
        seen.append((sql, params))
        return None

    monkeypatch.setattr(admin.pg_service, "query_one", fake_query_one)
    actor = {"id": "a1", "role": "admin", "company_id": "comp_a"}
    with pytest.raises(HTTPException) as exc:
        admin._managed_target("user_in_comp_b", actor, company_id="comp_a")
    assert exc.value.status_code == 404
    assert any("company_id = %s" in sql and "comp_a" in (params or ()) for sql, params in seen)


def test_users_endpoints_tenant_scoped_and_cross_tenant_404_or_403(monkeypatch):
    seen_queries: list[tuple[str, tuple]] = []

    def fake_query(sql, params=None):
        seen_queries.append((sql, params))
        return [
            {
                "id": "u_a",
                "username": "alice",
                "email": "alice@acme.com",
                "role": "pengguna",
                "is_active": True,
                "email_verified": True,
                "created_at": "2026-12-01 00:00:00",
                "last_login": None,
            }
        ]

    def fake_query_one(sql, params=None):
        seen_queries.append((sql, params))
        return None

    monkeypatch.setattr(admin.pg_service, "query", fake_query)
    monkeypatch.setattr(admin.pg_service, "query_one", fake_query_one)

    admin_a = _actor("admin", uid="adm_a", company_id="comp_a", company_slug="acme", company_name="Acme")
    client = TestClient(_admin_app(admin_a))

    # List & export filter by tenant["id"]
    r_list = client.get("/api/admin/users")
    assert r_list.status_code == 200
    assert any("company_id = %s" in sql and params == ("comp_a",) for sql, params in seen_queries)

    r_exp = client.get("/api/admin/users/export")
    assert r_exp.status_code == 200
    assert "alice@acme.com" in r_exp.text

    # Cross-tenant company_slug rejected (403)
    assert client.get("/api/admin/users", params={"company_slug": "other"}).status_code == 403
    assert client.get("/api/admin/users/export", params={"company_slug": "other"}).status_code == 403

    # Cross-tenant user_id on get and all mutations returns 404
    assert client.get("/api/admin/users/user_in_comp_b").status_code == 404
    assert client.post("/api/admin/users/user_in_comp_b/force-logout").status_code == 404
    assert client.post("/api/admin/users/user_in_comp_b/reset-password").status_code == 404
    assert client.patch("/api/admin/users/user_in_comp_b/email-verified", json={"email_verified": True}).status_code == 404
    assert client.patch("/api/admin/users/user_in_comp_b/role", json={"role": "manajer"}).status_code == 404
    assert client.patch("/api/admin/users/user_in_comp_b/status", json={"is_active": False}).status_code == 404
    assert client.post("/api/admin/users/user_in_comp_b/unlock").status_code == 404


# ── /dashboard isolation ─────────────────────────────────────────────────────


def test_admin_dashboard_returns_company_and_tenant_scoped_counts(monkeypatch):
    seen_query_one: list[tuple[str, tuple | None]] = []

    def fake_query(sql, params=None):
        if "FROM regulations" in sql and "GROUP BY klasifikasi" in sql:
            return [{"klasifikasi": "Umum", "count": 2}]
        if "FROM regulations" in sql and "GROUP BY jenis" in sql:
            return [{"jenis": "POJK", "count": 2}]
        if "FROM regulations" in sql:
            return [{"id": 1, "judul": "POJK 1", "status": "Berlaku", "nomor": "1", "jenis": "POJK"}]
        return []

    def fake_query_one(sql, params=None):
        seen_query_one.append((sql, params))
        if "FROM companies" in sql and params == ("comp-b",):
            return {"id": "comp_b", "name": "Beta Corp", "slug": "comp-b", "is_active": True}
        if "FROM access_grants" in sql:
            return {"n": 4 if params == ("comp_a",) else 9}
        if "FROM users" in sql and "COUNT(*)" in sql:
            return {"n": 7 if params == ("comp_a",) else 15}
        return {"1": 1}

    monkeypatch.setattr(admin.pg_service, "query", fake_query)
    monkeypatch.setattr(admin.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(tenant_service.pg_service, "query_one", fake_query_one)

    admin_a = _actor("admin", company_id="comp_a", company_slug="acme", company_name="Acme")
    client_a = TestClient(_admin_app(admin_a))
    r = client_a.get("/api/admin/dashboard")
    assert r.status_code == 200
    body = r.json()
    assert body["company"] == {"id": "comp_a", "name": "Acme", "slug": "acme"}
    assert body["doc_status"]["Berlaku"] == 1
    assert body["active_grants"] == 4
    assert body["active_users"] == 7
    assert any("recipient.company_id = %s" in sql and params == ("comp_a",) for sql, params in seen_query_one)
    assert any("FROM users" in sql and "company_id = %s" in sql and params == ("comp_a",) for sql, params in seen_query_one)

    # Admin cannot switch to another company
    assert client_a.get("/api/admin/dashboard", params={"company_slug": "comp-b"}).status_code == 403

    # Super admin can switch via ?company_slug=comp-b
    super_admin = _actor("super_admin", uid="sa1", company_id=None, company_slug=None, company_name=None)
    client_sa = TestClient(_admin_app(super_admin))
    r_sa = client_sa.get("/api/admin/dashboard", params={"company_slug": "comp-b"})
    assert r_sa.status_code == 200
    body_sa = r_sa.json()
    assert body_sa["company"] == {"id": "comp_b", "name": "Beta Corp", "slug": "comp-b"}
    assert body_sa["active_grants"] == 9
    assert body_sa["active_users"] == 15


# ── /audit-logs & /audit-logs/export isolation ───────────────────────────────


def test_audit_logs_and_export_filter_by_company_id_excluding_null_and_other(monkeypatch):
    # Synthetic store containing rows from comp_a, comp_b, and NULL (personal/system)
    rows_store = [
        {"id": 1, "timestamp": "2026-12-05 10:00:00", "user_id": "u_a", "username": "alice", "action_type": "LOGIN_SUCCESS", "resource_id": "alice", "details": "ok", "a_cid": "comp_a", "u_cid": "comp_a"},
        {"id": 2, "timestamp": "2026-12-05 10:01:00", "user_id": "u_a_legacy", "username": "alice2", "action_type": "SEARCH", "resource_id": "", "details": "q", "a_cid": None, "u_cid": "comp_a"},
        {"id": 3, "timestamp": "2026-12-05 10:02:00", "user_id": "u_b", "username": "bob", "action_type": "LOGIN_SUCCESS", "resource_id": "bob", "details": "other", "a_cid": "comp_b", "u_cid": "comp_b"},
        {"id": 4, "timestamp": "2026-12-05 10:03:00", "user_id": "u_personal", "username": "gmail_user", "action_type": "REGISTER", "resource_id": "gmail_user", "details": "personal", "a_cid": None, "u_cid": None},
        {"id": 5, "timestamp": "2026-12-05 10:04:00", "user_id": "", "username": None, "action_type": "RETENTION_SWEEP", "resource_id": "system", "details": "sys", "a_cid": None, "u_cid": None},
    ]

    seen_sql: list[tuple[str, list | tuple | None]] = []

    def _apply_company_filter(sql: str, params):
        # Verify the SQL uses COALESCE(a.company_id, u.company_id) = %s
        assert "COALESCE(a.company_id, u.company_id) = %s" in sql
        target_cid = params[0] if isinstance(params, (list, tuple)) else None
        return [r for r in rows_store if (r["a_cid"] or r["u_cid"]) == target_cid]

    def fake_query_one(sql, params=None):
        seen_sql.append((sql, params))
        matched = _apply_company_filter(sql, params)
        return {"n": len(matched)}

    def fake_query(sql, params=None):
        seen_sql.append((sql, params))
        matched = _apply_company_filter(sql, params)
        if "SELECT DISTINCT" in sql:
            return [{"action_type": r["action_type"]} for r in matched]
        return [{k: v for k, v in r.items() if k not in ("a_cid", "u_cid")} for r in matched]

    monkeypatch.setattr(admin.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(admin.pg_service, "query", fake_query)

    admin_a = _actor("admin", company_id="comp_a", company_slug="acme", company_name="Acme")
    client = TestClient(_admin_app(admin_a))

    res = client.get("/api/admin/audit-logs")
    assert res.status_code == 200
    body = res.json()
    assert body["total"] == 2
    assert {row["id"] for row in body["logs"]} == {1, 2}
    assert all(row["user_id"] not in ("u_b", "u_personal", "") for row in body["logs"])

    exp = client.get("/api/admin/audit-logs/export", params={"format": "json"})
    assert exp.status_code == 200
    exp_ids = {row["id"] for row in exp.json()}
    assert exp_ids == {1, 2}

    assert client.get("/api/admin/audit-logs", params={"company_slug": "other"}).status_code == 403
    assert client.get("/api/admin/audit-logs/export", params={"company_slug": "other"}).status_code == 403


# ── log_audit resolves company_id ────────────────────────────────────────────


def test_log_audit_resolves_company_id_from_user_or_explicit(monkeypatch):
    executed: list[tuple[str, tuple]] = []

    def fake_query_one(sql, params=None):
        if params == ("u_comp",):
            return {"company_id": "comp_a"}
        return None

    def fake_execute(sql, params=None):
        executed.append((sql, params))
        return 1

    monkeypatch.setattr(db_service.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(db_service.pg_service, "execute", fake_execute)

    # 1. Explicit company_id passed
    db_service.log_audit("sa1", "FORCE_LOGOUT", "u1", "details", company_id="comp_b")
    sql1, params1 = executed[-1]
    assert "company_id" in sql1
    assert params1[-1] == "comp_b"

    # 2. Omitted company_id resolved via users.company_id
    db_service.log_audit("u_comp", "LOGIN_SUCCESS", "u_comp", "ok")
    sql2, params2 = executed[-1]
    assert "company_id" in sql2
    assert params2[-1] == "comp_a"

    # 3. Unknown / empty user_id -> company_id=None
    db_service.log_audit("", "LOGIN_FAILURE", "ghost", "bad")
    sql3, params3 = executed[-1]
    assert params3[-1] is None


# ── qa_audit_service & /qa-* isolation ───────────────────────────────────────


def test_qa_audit_service_stores_and_filters_by_company_id(monkeypatch):
    inserted: list[tuple[str, tuple]] = []
    queried: list[tuple[str, tuple | None]] = []

    def fake_query_one(sql, params=None):
        queried.append((sql, params))
        if "SELECT company_id FROM users" in sql:
            return {"company_id": "comp_from_db"}
        if "INSERT INTO ai_qa_audit_logs" in sql:
            inserted.append((sql, params))
            return {"id": 99}
        if "COUNT(*)" in sql:
            return {"cnt": 0}
        return None

    def fake_query(sql, params=None):
        queried.append((sql, params))
        return []

    monkeypatch.setattr(qa_audit_service.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(qa_audit_service.pg_service, "query", fake_query)

    # 1. record_qa_audit reads company_id from user dict
    aid1 = qa_audit_service.record_qa_audit(
        user={"id": "u1", "username": "alice", "company_id": "comp_a"},
        flow_type="chat",
        question_text="Q1",
        answer_text="A1",
    )
    assert aid1 == 99
    assert "company_id" in inserted[-1][0]
    assert "comp_a" in inserted[-1][1]

    # 2. record_qa_audit falls back to users.company_id when omitted from user dict
    aid2 = qa_audit_service.record_qa_audit(
        user={"id": "u2", "username": "bob"},
        flow_type="summary_report",
        question_text="Q2",
        answer_text="A2",
    )
    assert aid2 == 99
    assert "comp_from_db" in inserted[-1][1]

    # 3. query_qa_audit_logs, export_qa_audit_logs, get_qa_analytics filter by company_id
    queried.clear()
    qa_audit_service.query_qa_audit_logs(company_id="comp_a")
    assert any("company_id = %s" in sql and "comp_a" in (params or ()) for sql, params in queried)

    queried.clear()
    qa_audit_service.export_qa_audit_logs(company_id="comp_a")
    assert any("company_id = %s" in sql and "comp_a" in (params or ()) for sql, params in queried)

    queried.clear()
    qa_audit_service.get_qa_analytics(period="30d", min_rated=3, company_id="comp_a")
    assert sum(1 for sql, params in queried if "company_id = %s" in sql and "comp_a" in (params or ())) >= 4


def test_qa_admin_endpoints_pass_tenant_company_id(monkeypatch):
    calls: list[tuple[str, str | None]] = []

    monkeypatch.setattr(
        qa_audit_service,
        "query_qa_audit_logs",
        lambda **kw: calls.append(("query", kw.get("company_id"))) or {"logs": [], "total": 0, "page": 1, "page_size": 20, "flow_types": [], "topics": []},
    )
    monkeypatch.setattr(
        qa_audit_service,
        "export_qa_audit_logs",
        lambda **kw: calls.append(("export", kw.get("company_id"))) or [],
    )
    monkeypatch.setattr(
        qa_audit_service,
        "get_qa_analytics",
        lambda **kw: calls.append(("analytics", kw.get("company_id"))) or {"period": "30d", "most_asked_by_topic": [], "trend": [], "trend_topics": [], "satisfaction_ranking": [], "lowest_satisfaction_topic": None},
    )

    admin_a = _actor("admin", company_id="comp_a", company_slug="acme", company_name="Acme")
    client = TestClient(_admin_app(admin_a))

    assert client.get("/api/admin/qa-audit-logs").status_code == 200
    assert client.get("/api/admin/qa-audit-logs/export", params={"format": "json"}).status_code == 200
    assert client.get("/api/admin/qa-analytics").status_code == 200
    assert calls == [("query", "comp_a"), ("export", "comp_a"), ("analytics", "comp_a")]

    assert client.get("/api/admin/qa-audit-logs", params={"company_slug": "other"}).status_code == 403
    assert client.get("/api/admin/qa-audit-logs/export", params={"company_slug": "other"}).status_code == 403
    assert client.get("/api/admin/qa-analytics", params={"company_slug": "other"}).status_code == 403


# ── /traceability* ownership checks ──────────────────────────────────────────


def test_traceability_bundle_and_export_enforce_tenant_ownership(monkeypatch):
    def fake_query(sql, params=None):
        return []

    monkeypatch.setattr(admin.pg_service, "query", fake_query)

    admin_a = _actor("admin", company_id="comp_a", company_slug="acme", company_name="Acme")
    client = TestClient(_admin_app(admin_a))

    # 1. Owned by comp_a via compliance_history -> 200
    monkeypatch.setattr(admin.pg_service, "query_one", lambda sql, params=None: {"company_id": "comp_a"} if "compliance_history" in sql else None)
    assert client.get("/api/admin/traceability/rep-a").status_code == 200
    assert client.get("/api/admin/traceability/rep-a/export").status_code == 200

    # 2. Owned by comp_b via compliance_history -> 403/404
    monkeypatch.setattr(admin.pg_service, "query_one", lambda sql, params=None: {"company_id": "comp_b"} if "compliance_history" in sql else None)
    assert client.get("/api/admin/traceability/rep-b").status_code in (403, 404)
    assert client.get("/api/admin/traceability/rep-b/export").status_code in (403, 404)

    # 3. Unscoped/personal owner (company_id=None) -> 403/404
    monkeypatch.setattr(admin.pg_service, "query_one", lambda sql, params=None: {"company_id": None})
    assert client.get("/api/admin/traceability/rep-personal").status_code in (403, 404)

    # 4. No compliance_history row, fallback to ai_qa_audit_logs.company_id -> allows comp_a, blocks comp_b
    monkeypatch.setattr(
        admin.pg_service,
        "query_one",
        lambda sql, params=None: None if "compliance_history" in sql else {"company_id": "comp_a"},
    )
    assert client.get("/api/admin/traceability/rep-qa-a").status_code == 200

    monkeypatch.setattr(
        admin.pg_service,
        "query_one",
        lambda sql, params=None: None if "compliance_history" in sql else {"company_id": "comp_b"},
    )
    assert client.get("/api/admin/traceability/rep-qa-b").status_code in (403, 404)

    # 5. Cross-tenant ?company_slug rejected
    assert client.get("/api/admin/traceability/rep-a", params={"company_slug": "other"}).status_code == 403


# ── /kg-exclusions* restricted to super_admin and insinyur ti ────────────────


def test_kg_exclusions_rejects_admin_and_allows_super_admin_and_insinyur_ti(monkeypatch):
    monkeypatch.setattr(admin.pg_service, "query", lambda sql, params=None: [])
    monkeypatch.setattr(admin.pg_service, "query_one", lambda sql, params=None: None)
    monkeypatch.setattr(admin.pg_service, "execute", lambda sql, params=None: 1)

    class _DummyConn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def execute(self, sql, params=None):
            class _Cur:
                rowcount = 0
                def fetchall(self):
                    return []
            return _Cur()

    monkeypatch.setattr(admin.pg_service, "get_conn", lambda: _DummyConn())

    for denied_role in ("admin", "sekretaris perusahaan", "direktur", "manajer", "pengguna"):
        c = TestClient(_admin_app(_actor(denied_role)))
        assert c.get("/api/admin/kg-exclusions").status_code == 403
        assert c.post("/api/admin/kg-exclusions", json={"entity_name": "PT Test"}).status_code == 403
        assert c.delete("/api/admin/kg-exclusions/1").status_code == 403
        assert c.get("/api/admin/kg-exclusions/preview", params={"entity_name": "PT Test"}).status_code == 403

    for allowed_role in ("super_admin", "insinyur ti"):
        c = TestClient(_admin_app(_actor(allowed_role, company_id=None, company_slug=None, company_name=None)))
        assert c.get("/api/admin/kg-exclusions").status_code == 200
        assert c.post("/api/admin/kg-exclusions", json={"entity_name": "PT Test"}).status_code == 200
        assert c.delete("/api/admin/kg-exclusions/1").status_code == 200
        assert c.get("/api/admin/kg-exclusions/preview", params={"entity_name": "PT Test"}).status_code == 200


# ── /taxonomy mutations restricted to super_admin and insinyur ti ────────────


def test_taxonomy_mutation_rejects_company_admin():
    with pytest.raises(HTTPException) as exc:
        taxonomy.check_permission({"id": "a1", "role": "admin"})
    assert exc.value.status_code == 403


def test_taxonomy_mutation_rbac_matrix(monkeypatch):
    for denied in ("admin", "sekretaris perusahaan", "direktur", "manajer", "pengguna"):
        with pytest.raises(HTTPException) as exc:
            taxonomy.check_permission({"id": "u1", "role": denied})
        assert exc.value.status_code == 403

    for allowed in ("super_admin", "insinyur ti"):
        taxonomy.check_permission({"id": "u1", "role": allowed})

    monkeypatch.setattr(taxonomy.pg_service, "query", lambda sql, params=None: [])
    c_admin = TestClient(_admin_app(_actor("admin")))
    assert c_admin.get("/api/taxonomy").status_code == 200
    assert c_admin.post("/api/taxonomy", json={"name": "New Type"}).status_code == 403
    assert c_admin.put("/api/taxonomy/1", json={"name": "Renamed"}).status_code == 403
    assert c_admin.delete("/api/taxonomy/1").status_code == 403


# ── admin_access_grants isolation ────────────────────────────────────────────


def test_admin_access_grants_filters_and_rejects_cross_tenant_grant_id(monkeypatch):
    seen_queries: list[tuple[str, tuple | list | None]] = []
    lock_queries: list[tuple[str, tuple | None]] = []

    def fake_query(sql, params=None):
        seen_queries.append((sql, params))
        return []

    def fake_query_one(sql, params=None):
        seen_queries.append((sql, params))
        return {"n": 0}

    class _CrossTenantConn:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def transaction(self):
            return self
        def execute(self, sql, params=None):
            lock_queries.append((sql, params))
            class _Cur:
                def fetchone(self):
                    return None
            return _Cur()

    monkeypatch.setattr(admin_access_grants.pg_service, "query", fake_query)
    monkeypatch.setattr(admin_access_grants.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(admin_access_grants.pg_service, "get_conn", lambda: _CrossTenantConn())

    admin_a = _actor("admin", company_id="comp_a", company_slug="acme", company_name="Acme")
    client = TestClient(_admin_app(admin_a))
    gid = str(uuid.uuid4())

    # List, /ids, /history all filter by recipient.company_id = comp_a
    assert client.get("/api/admin/access-grants").status_code == 200
    assert any("recipient.company_id = %s" in sql and "comp_a" in (params or ()) for sql, params in seen_queries)

    seen_queries.clear()
    assert client.get("/api/admin/access-grants/ids").status_code == 200
    assert any("recipient.company_id = %s" in sql and "comp_a" in (params or ()) for sql, params in seen_queries)

    seen_queries.clear()
    assert client.get("/api/admin/access-grants/history").status_code == 200
    assert any("recipient.company_id" in sql and "comp_a" in (params or ()) for sql, params in seen_queries)

    # Cross-tenant grant_id on all single mutations returns HTTP 404
    assert client.post(f"/api/admin/access-grants/{gid}/revoke").status_code == 404
    assert client.patch(f"/api/admin/access-grants/{gid}/expiry", json={"mode": "never"}).status_code == 404
    assert client.patch(f"/api/admin/access-grants/{gid}/permission", json={"permission": "read"}).status_code == 404
    assert client.patch(f"/api/admin/access-grants/{gid}/reason-visibility", json={"reason_visible": False}).status_code == 404
    assert client.post(f"/api/admin/access-grants/{gid}/reveal-reason").status_code == 404
    assert all("recipient.company_id = %s" in sql and params == (gid, "comp_a") for sql, params in lock_queries)

    # Cross-tenant grant_id in /bulk fails with code="not_found"
    bulk_res = client.post("/api/admin/access-grants/bulk", json={"action": "revoke", "ids": [gid]})
    assert bulk_res.status_code == 200
    assert bulk_res.json()["results"] == [{"id": gid, "ok": False, "code": "not_found"}]

    # Admin cannot query another company_slug
    assert client.get("/api/admin/access-grants", params={"company_slug": "other"}).status_code == 403
    assert client.get("/api/admin/access-grants/history", params={"company_slug": "other"}).status_code == 403
