"""Unit and router tests for Task 6: Company email invitations & accept-invite."""
from __future__ import annotations

import email as email_stdlib
import hashlib
import smtplib
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from psycopg import errors as pg_errors

import auth
from routers import admin, platform_companies
from services import email_service, invite_service, pg_service, tenant_service


# ── Helpers ───────────────────────────────────────────────────────────────────


def _build_admin_app(actor: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(admin.router)
    if actor is not None:
        app.dependency_overrides[auth.get_current_user] = lambda: actor
    return app


def _build_platform_app(actor: dict | None = None) -> FastAPI:
    app = FastAPI()
    app.include_router(platform_companies.router)
    if actor is not None:
        app.dependency_overrides[auth.get_current_user] = lambda: actor
    return app


def _build_auth_app() -> FastAPI:
    app = FastAPI()
    app.include_router(auth.router, prefix="/api/auth")
    return app


# ── invite_service.create_invitation tests ────────────────────────────────────


def test_create_invitation_blocks_role_at_or_above_actor():
    with pytest.raises(HTTPException) as exc:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email="a@acme.co.id",
            role="admin",
            invited_by="u1",
            actor_level=4,
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc_higher:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email="a@acme.co.id",
            role="sekretaris perusahaan",
            invited_by="u1",
            actor_level=4,
        )
    assert exc_higher.value.status_code == 403

    with pytest.raises(HTTPException) as exc_sa:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email="a@acme.co.id",
            role="super_admin",
            invited_by="sa1",
            actor_level=7,
        )
    assert exc_sa.value.status_code == 403

    with pytest.raises(HTTPException) as exc_unknown:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email="a@acme.co.id",
            role="nonexistent_role",
            invited_by="sa1",
            actor_level=7,
        )
    assert exc_unknown.value.status_code == 400


@pytest.mark.parametrize("bad_email", ["", "   ", "a b@acme.co.id", "not-an-email", "@acme.co.id", "user@"])
def test_create_invitation_rejects_invalid_email(bad_email):
    with pytest.raises(HTTPException) as exc:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email=bad_email,
            role="pengguna",
            invited_by="u1",
            actor_level=4,
        )
    assert exc.value.status_code == 400


def test_create_invitation_rejects_existing_active_user(monkeypatch):
    seen: list[tuple[str, tuple | None]] = []

    def fake_query_one(sql, params=None):
        seen.append((sql, params))
        return {"id": "u_existing"}

    monkeypatch.setattr(pg_service, "query_one", fake_query_one)

    with pytest.raises(HTTPException) as exc:
        invite_service.create_invitation(
            company_id="comp_1",
            company_name="Acme",
            email="  Alice@Acme.co.id  ",
            role="manajer",
            invited_by="u1",
            actor_level=4,
        )
    assert exc.value.status_code == 400
    assert any("LOWER(email) = %s" in sql and params == ("alice@acme.co.id",) for sql, params in seen)


def test_create_invitation_hashes_token_returns_invite_url_and_handles_unconfigured_smtp(monkeypatch):
    inserted: list[tuple[str, tuple]] = []
    audits: list[tuple] = []
    now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=timezone.utc)
    expires = now + timedelta(days=7)

    monkeypatch.setenv("FRONTEND_URL", "https://app.legpro.test/")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    monkeypatch.setattr(email_service, "SMTP_USER", "")
    monkeypatch.setattr(email_service, "SMTP_PASS", "")
    monkeypatch.setattr(pg_service, "query_one", lambda sql, params=None: None)

    def fake_execute_returning(sql, params=None):
        inserted.append((sql, params))
        inv_id, cid, email, role, token_hash, invited_by = params
        return [
            {
                "id": inv_id,
                "company_id": cid,
                "email": email,
                "role": role,
                "expires_at": expires,
            }
        ]

    monkeypatch.setattr(pg_service, "execute_returning", fake_execute_returning)
    monkeypatch.setattr(invite_service, "log_audit", lambda *args, **kwargs: audits.append((args, kwargs)))

    res = invite_service.create_invitation(
        company_id="comp_1",
        company_name="Acme Corp",
        email="  NewUser@Acme.CO.ID ",
        role="Manajer",
        invited_by="adm_1",
        actor_level=4,
    )

    assert set(res.keys()) == {"id", "company_id", "email", "role", "expires_at", "invite_url", "email_sent"}
    assert res["company_id"] == "comp_1"
    assert res["email"] == "newuser@acme.co.id"
    assert res["role"] == "manajer"
    assert res["email_sent"] is False
    assert res["invite_url"].startswith("https://app.legpro.test/accept-invite?token=")

    raw_token = res["invite_url"].split("token=", 1)[1]
    assert len(raw_token) >= 20
    expected_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    assert len(inserted) == 1
    sql, params = inserted[0]
    assert "INSERT INTO company_invitations" in sql
    assert "INTERVAL '7 days'" in sql
    assert expected_hash in params
    assert raw_token not in params

    assert len(audits) == 1
    audit_args, audit_kwargs = audits[0]
    assert audit_args[0] == "adm_1"
    assert audit_args[1] == "INVITE_USER"
    assert raw_token not in (audit_args[3] or "")
    assert audit_kwargs.get("company_id") == "comp_1"


# ── email_service.send_invite_email tests ─────────────────────────────────────


def test_send_invite_email_handles_unconfigured_sent_and_smtp_errors(monkeypatch):
    # 1. Unconfigured -> False without calling smtplib
    monkeypatch.setattr(email_service, "SMTP_USER", "")
    monkeypatch.setattr(email_service, "SMTP_PASS", "")
    monkeypatch.delenv("SMTP_USER", raising=False)
    monkeypatch.delenv("SMTP_PASS", raising=False)
    assert email_service.send_invite_email("u@acme.co.id", "Acme", "Manajer", "https://app/accept-invite?token=abc", "Admin") is False

    # 2. Configured -> sends HTML email via SMTP context manager and returns True
    sent_messages: list[tuple[str, str, str]] = []
    smtp_instances: list = []

    class FakeSMTP:
        def __init__(self, host, port):
            self.host = host
            self.port = port
            self.started_tls = False
            self.logged_in = None
            self.closed = False
            self.exited = False
            self.fail_on_sendmail = False
            smtp_instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            self.exited = True
            self.quit()
            return False

        def starttls(self):
            self.started_tls = True

        def login(self, user, password):
            self.logged_in = (user, password)

        def sendmail(self, from_addr, to_addr, msg):
            if self.fail_on_sendmail:
                raise smtplib.SMTPException("send failed")
            sent_messages.append((from_addr, to_addr, msg))

        def quit(self):
            self.closed = True

    monkeypatch.setattr(email_service, "SMTP_USER", "noreply@legpro.test")
    monkeypatch.setattr(email_service, "SMTP_PASS", "app-secret")
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)

    ok = email_service.send_invite_email(
        to_email="bob@acme.co.id",
        company_name="Acme <Corp>",
        role_label="Manajer",
        invite_url="https://app.legpro.test/accept-invite?token=tok123",
        inviter_name="Alice",
    )
    assert ok is True
    assert len(sent_messages) == 1
    assert smtp_instances[-1].exited is True
    assert smtp_instances[-1].closed is True
    from_addr, to_addr, raw_msg = sent_messages[0]
    assert from_addr == "noreply@legpro.test"
    assert to_addr == "bob@acme.co.id"
    parsed_msg = email_stdlib.message_from_string(raw_msg)
    html_parts = [
        part.get_payload(decode=True).decode("utf-8")
        for part in parsed_msg.walk()
        if part.get_content_type() == "text/html"
    ]
    assert html_parts
    assert "https://app.legpro.test/accept-invite?token=tok123" in html_parts[0]
    assert "Acme &lt;Corp&gt;" in html_parts[0]

    # 3. SMTP failure during sendmail closes socket via context manager and returns False
    class FailingSendSMTP(FakeSMTP):
        def __init__(self, host, port):
            super().__init__(host, port)
            self.fail_on_sendmail = True

    monkeypatch.setattr(smtplib, "SMTP", FailingSendSMTP)
    assert email_service.send_invite_email("bob@acme.co.id", "Acme", "Manajer", "https://app/accept-invite?token=tok123") is False
    assert smtp_instances[-1].exited is True
    assert smtp_instances[-1].closed is True

    # 4. SMTP connection failure -> returns False gracefully
    class BrokenSMTP:
        def __init__(self, host, port):
            raise ConnectionRefusedError("smtp down")

    monkeypatch.setattr(smtplib, "SMTP", BrokenSMTP)
    assert email_service.send_invite_email("bob@acme.co.id", "Acme", "Manajer", "https://app/accept-invite?token=tok123") is False


# ── Admin router invite endpoints ─────────────────────────────────────────────


@pytest.mark.parametrize("role", ["pengguna", "manajer", "direktur", "sekretaris perusahaan", "insinyur ti"])
def test_admin_invite_endpoints_reject_non_admin_roles(role):
    actor = {"id": "u1", "username": "actor", "role": role, "company_id": "comp_a", "company_slug": "acme", "company_name": "Acme"}
    client = TestClient(_build_admin_app(actor))
    assert client.post("/api/admin/users/invite", json={"email": "x@acme.com", "role": "pengguna"}).status_code == 403
    assert client.get("/api/admin/users/invitations").status_code == 403
    assert client.post("/api/admin/users/invitations/inv_1/revoke").status_code == 403


def test_admin_invite_list_and_revoke_tenant_scoped(monkeypatch):
    now = datetime(2026, 12, 5, 13, 0, 0, tzinfo=timezone.utc)
    seen_queries: list[tuple[str, tuple | None]] = []
    create_calls: list[dict] = []

    def fake_create_invitation(**kwargs):
        create_calls.append(kwargs)
        return {
            "id": "inv_123",
            "company_id": kwargs["company_id"],
            "email": kwargs["email"],
            "role": kwargs["role"],
            "expires_at": (now + timedelta(days=7)).isoformat(),
            "invite_url": "http://localhost:5173/accept-invite?token=raw",
            "email_sent": False,
        }

    def fake_query(sql, params=None):
        seen_queries.append((sql, params))
        return [
            {
                "id": "inv_123",
                "company_id": "comp_a",
                "email": "new@acme.com",
                "role": "manajer",
                "invited_by": "adm_a",
                "invited_by_username": "admin_acme",
                "expires_at": now + timedelta(days=7),
                "created_at": now,
            }
        ]

    def fake_execute_returning(sql, params=None):
        seen_queries.append((sql, params))
        inv_id, cid = params
        if inv_id == "inv_123" and cid == "comp_a":
            return [{"id": "inv_123", "company_id": "comp_a", "email": "new@acme.com", "role": "manajer", "revoked_at": now}]
        return []

    monkeypatch.setattr(invite_service, "create_invitation", fake_create_invitation)
    monkeypatch.setattr(invite_service.pg_service, "query", fake_query)
    monkeypatch.setattr(invite_service.pg_service, "execute_returning", fake_execute_returning)
    monkeypatch.setattr(invite_service, "log_audit", lambda *a, **kw: None)

    admin_a = {"id": "adm_a", "username": "admin_acme", "role": "admin", "company_id": "comp_a", "company_slug": "acme", "company_name": "Acme"}
    client = TestClient(_build_admin_app(admin_a))

    # 1. Create invite -> scoped to comp_a, actor_level=4
    r_inv = client.post("/api/admin/users/invite", json={"email": "new@acme.com", "role": "manajer"})
    assert r_inv.status_code == 200
    assert r_inv.json()["id"] == "inv_123"
    assert create_calls[0]["company_id"] == "comp_a"
    assert create_calls[0]["actor_level"] == 4

    # 2. Cross-tenant company_slug rejected (403)
    assert client.post("/api/admin/users/invite", params={"company_slug": "other"}, json={"email": "x@other.com", "role": "pengguna"}).status_code == 403
    assert client.get("/api/admin/users/invitations", params={"company_slug": "other"}).status_code == 403
    assert client.post("/api/admin/users/invitations/inv_123/revoke", params={"company_slug": "other"}).status_code == 403

    # 3. List pending invitations (must NOT route to /users/{user_id}!)
    r_list = client.get("/api/admin/users/invitations")
    assert r_list.status_code == 200
    body_list = r_list.json()
    assert len(body_list["invitations"]) == 1
    assert body_list["invitations"][0]["id"] == "inv_123"
    assert "token_hash" not in body_list["invitations"][0]
    assert any(
        "accepted_at is null and" in " ".join(sql.split()).lower()
        and "revoked_at is null" in " ".join(sql.split()).lower()
        and params == ("comp_a",)
        for sql, params in seen_queries
    )

    # 4. Revoke own tenant's pending invitation -> 200; missing / cross-tenant -> 404
    r_rev = client.post("/api/admin/users/invitations/inv_123/revoke")
    assert r_rev.status_code == 200
    assert client.post("/api/admin/users/invitations/inv_other_tenant/revoke").status_code == 404


def test_super_admin_can_target_company_slug_on_admin_invite(monkeypatch):
    monkeypatch.setattr(
        tenant_service.pg_service,
        "query_one",
        lambda sql, params=None: {"id": "comp_b", "name": "Beta", "slug": "beta", "is_active": True},
    )
    captured: list[dict] = []
    monkeypatch.setattr(
        invite_service,
        "create_invitation",
        lambda **kw: captured.append(kw) or {"id": "inv_sa", "company_id": kw["company_id"], "email": kw["email"], "role": kw["role"], "expires_at": "2026-12-12T00:00:00Z", "invite_url": "https://app/accept-invite?token=t", "email_sent": True},
    )
    sa = {"id": "sa1", "username": "root", "role": "super_admin", "company_id": None, "company_slug": None, "company_name": None}
    client = TestClient(_build_admin_app(sa))
    r = client.post("/api/admin/users/invite", params={"company_slug": "beta"}, json={"email": "boss@beta.co.id", "role": "admin"})
    assert r.status_code == 200
    assert captured[0]["company_id"] == "comp_b"
    assert captured[0]["role"] == "admin"
    assert captured[0]["actor_level"] == 7


# ── Platform super_admin invite-admin endpoint ────────────────────────────────


def test_platform_invite_admin_rbac_404_and_calls_invite_service(monkeypatch):
    # Non-super_admin rejected
    c_adm = TestClient(_build_platform_app({"id": "a1", "username": "adm", "role": "admin"}))
    assert c_adm.post("/api/platform/companies/comp_1/invite-admin", json={"email": "x@acme.com"}).status_code == 403

    # Missing company -> 404
    monkeypatch.setattr(platform_companies.pg_service, "query_one", lambda sql, params=None: None)
    c_sa = TestClient(_build_platform_app({"id": "sa1", "username": "root", "role": "super_admin"}))
    assert c_sa.post("/api/platform/companies/comp_missing/invite-admin", json={"email": "x@acme.com"}).status_code == 404

    # Existing company -> calls create_invitation with role='admin', actor_level=7
    monkeypatch.setattr(
        platform_companies.pg_service,
        "query_one",
        lambda sql, params=None: {"id": "comp_1", "name": "Acme", "slug": "acme", "is_active": True},
    )
    called: list[dict] = []
    monkeypatch.setattr(
        invite_service,
        "create_invitation",
        lambda *args, **kwargs: called.append({"args": args, "kwargs": kwargs}) or {
            "id": "inv_adm",
            "company_id": "comp_1",
            "email": "admin@acme.com",
            "role": "admin",
            "expires_at": "2026-12-12T00:00:00Z",
            "invite_url": "http://localhost:5173/accept-invite?token=abc",
            "email_sent": False,
        },
    )
    r = c_sa.post("/api/platform/companies/comp_1/invite-admin", json={"email": "admin@acme.com"})
    assert r.status_code == 200
    assert r.json()["role"] == "admin"
    assert r.json()["company_id"] == "comp_1"
    assert len(called) == 1


# ── Public auth invite & accept-invite endpoints ──────────────────────────────


def test_get_invite_and_accept_invite_reject_missing_revoked_accepted_and_expired(monkeypatch):
    client = TestClient(_build_auth_app())
    now = datetime.now(timezone.utc)

    states = {
        "missing": None,
        "revoked": {
            "id": "inv_r", "company_id": "comp_1", "email": "u@acme.com", "role": "pengguna",
            "expires_at": now + timedelta(days=3), "accepted_at": None, "revoked_at": now - timedelta(hours=1),
            "company_name": "Acme", "company_slug": "acme",
        },
        "accepted": {
            "id": "inv_a", "company_id": "comp_1", "email": "u@acme.com", "role": "pengguna",
            "expires_at": now + timedelta(days=3), "accepted_at": now - timedelta(hours=1), "revoked_at": None,
            "company_name": "Acme", "company_slug": "acme",
        },
        "expired": {
            "id": "inv_e", "company_id": "comp_1", "email": "u@acme.com", "role": "pengguna",
            "expires_at": now - timedelta(minutes=5), "accepted_at": None, "revoked_at": None,
            "company_name": "Acme", "company_slug": "acme",
        },
    }
    hash_to_state = {hashlib.sha256(k.encode("utf-8")).hexdigest(): v for k, v in states.items()}

    def fake_query_one(sql, params=None):
        if "FROM company_invitations" in sql and params:
            return hash_to_state.get(params[0])
        return None

    monkeypatch.setattr(invite_service.pg_service, "query_one", fake_query_one)

    assert client.get("/api/auth/invite/missing").status_code in (404, 410)
    assert client.get("/api/auth/invite/revoked").status_code in (404, 410)
    assert client.get("/api/auth/invite/accepted").status_code in (404, 410)
    assert client.get("/api/auth/invite/expired").status_code in (404, 410)

    for bad_tok in ("missing", "revoked", "accepted", "expired"):
        r = client.post(
            "/api/auth/accept-invite",
            json={"token": bad_tok, "username": "valid_user", "password": "Str0ng!Passw0rd"},
        )
        assert r.status_code in (400, 404, 410)


def test_get_invite_returns_metadata_when_valid(monkeypatch):
    client = TestClient(_build_auth_app())
    now = datetime.now(timezone.utc)
    raw = "valid-invite-token"
    expected_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def fake_query_one(sql, params=None):
        if "FROM company_invitations" in sql and params == (expected_hash,):
            return {
                "id": "inv_ok",
                "company_id": "comp_1",
                "email": "alice@acme.co.id",
                "role": "direktur",
                "expires_at": now + timedelta(days=5),
                "accepted_at": None,
                "revoked_at": None,
                "company_name": "Acme Indonesia",
                "company_slug": "acme",
            }
        return None

    monkeypatch.setattr(invite_service.pg_service, "query_one", fake_query_one)
    res = client.get(f"/api/auth/invite/{raw}")
    assert res.status_code == 200
    body = res.json()
    assert body["email"] == "alice@acme.co.id"
    assert body["role"] == "direktur"
    assert body["company_name"] == "Acme Indonesia"
    assert body["company_slug"] == "acme"
    assert body["expires_at"]


def test_accept_invite_validates_fields_and_duplicates(monkeypatch):
    client = TestClient(_build_auth_app())
    now = datetime.now(timezone.utc)
    raw = "good-tok"
    expected_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()

    inv_row = {
        "id": "inv_1",
        "company_id": "comp_1",
        "email": "alice@acme.co.id",
        "role": "manajer",
        "expires_at": now + timedelta(days=5),
        "accepted_at": None,
        "revoked_at": None,
        "company_name": "Acme",
        "company_slug": "acme",
    }

    # Bad username & weak password -> 422
    assert client.post("/api/auth/accept-invite", json={"token": raw, "username": "ab", "password": "Str0ng!Passw0rd"}).status_code == 422
    assert client.post("/api/auth/accept-invite", json={"token": raw, "username": "alice_1", "password": "weak"}).status_code == 422

    # Duplicate username -> 400
    def dup_user_query_one(sql, params=None):
        if "FROM company_invitations" in sql and params == (expected_hash,):
            return inv_row
        if "lower(username)" in sql:
            return {"id": "u_dup"}
        return None

    monkeypatch.setattr(invite_service.pg_service, "query_one", dup_user_query_one)
    monkeypatch.setattr(auth.pg_service, "query_one", dup_user_query_one)
    r_dup_u = client.post("/api/auth/accept-invite", json={"token": raw, "username": "alice_1", "password": "Str0ng!Passw0rd"})
    assert r_dup_u.status_code == 400

    # Duplicate email -> 400
    def dup_email_query_one(sql, params=None):
        if "FROM company_invitations" in sql and params == (expected_hash,):
            return inv_row
        if "LOWER(email)" in sql:
            return {"id": "u_dup_email"}
        return None

    monkeypatch.setattr(auth.pg_service, "query_one", dup_email_query_one)
    r_dup_e = client.post("/api/auth/accept-invite", json={"token": raw, "username": "alice_1", "password": "Str0ng!Passw0rd"})
    assert r_dup_e.status_code == 400

    # UniqueViolation race inside transaction -> rolls back and returns 400
    monkeypatch.setattr(
        auth.pg_service,
        "query_one",
        lambda sql, params=None: inv_row if "FROM company_invitations" in sql else None,
    )

    tx_events: list[str] = []

    class _RaceConn:
        def __enter__(self):
            tx_events.append("enter")
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            tx_events.append("rollback" if exc_type else "commit")
            return False

        def execute(self, sql, params=None):
            if sql.startswith("UPDATE company_invitations"):
                class _Cur:
                    def fetchone(self_cur):
                        return {"id": inv_row["id"]}
                return _Cur()
            if sql.startswith("INSERT INTO users"):
                raise pg_errors.UniqueViolation("duplicate key")
            raise AssertionError(f"Unexpected SQL: {sql}")

    monkeypatch.setattr(auth.pg_service, "get_conn", lambda: _RaceConn())
    r_race = client.post("/api/auth/accept-invite", json={"token": raw, "username": "alice_1", "password": "Str0ng!Passw0rd"})
    assert r_race.status_code == 400
    assert tx_events == ["enter", "rollback"]

    # Concurrent claim race: UPDATE ... RETURNING id finds 0 rows -> 410 and no user INSERT
    claim_events: list[tuple[str, tuple | None]] = []

    class _ClaimLostConn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            claim_events.append(("rollback" if exc_type else "commit", None))
            return False

        def execute(self, sql, params=None):
            claim_events.append((sql, params))
            if sql.startswith("UPDATE company_invitations"):
                class _Cur:
                    def fetchone(self_cur):
                        return None
                return _Cur()
            raise AssertionError(f"Should not execute after lost claim: {sql}")

    monkeypatch.setattr(auth.pg_service, "get_conn", lambda: _ClaimLostConn())
    r_lost = client.post("/api/auth/accept-invite", json={"token": raw, "username": "alice_1", "password": "Str0ng!Passw0rd"})
    assert r_lost.status_code == 410
    assert any("rollback" == ev for ev, _ in claim_events)
    assert not any(sql.startswith("INSERT INTO users") for sql, _ in claim_events)


def test_accept_invite_creates_verified_user_marks_accepted_and_returns_jwt(monkeypatch):
    client = TestClient(_build_auth_app(), client=("10.0.0.2", 50000))
    now = datetime.now(timezone.utc)
    raw = "accept-me-token"
    expected_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    tx_log: list[tuple[str, tuple | None]] = []
    audits: list[tuple] = []

    inv_row = {
        "id": "inv_99",
        "company_id": "comp_acme",
        "email": "dina@acme.co.id",
        "role": "direktur",
        "expires_at": now + timedelta(days=5),
        "accepted_at": None,
        "revoked_at": None,
        "company_name": "Acme Corp",
        "company_slug": "acme",
    }

    def fake_query_one(sql, params=None):
        if "FROM company_invitations" in sql and params == (expected_hash,):
            return inv_row
        return None

    class _TxConn:
        def __enter__(self):
            tx_log.append(("enter", None))
            return self

        def __exit__(self, exc_type, exc_val, exc_tb):
            tx_log.append(("rollback" if exc_type else "commit", None))
            return False

        def execute(self, sql, params=None):
            tx_log.append((sql, params))

            class _Cur:
                def fetchone(self_cur):
                    return {"id": "inv_99"}

            return _Cur()

    monkeypatch.setattr(invite_service.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(auth.pg_service, "query_one", fake_query_one)
    monkeypatch.setattr(auth.pg_service, "get_conn", lambda: _TxConn())
    monkeypatch.setattr(auth, "log_audit", lambda *args, **kwargs: audits.append((args, kwargs)))

    res = client.post(
        "/api/auth/accept-invite",
        json={
            "token": raw,
            "username": "dina_dir",
            "password": "Str0ng!Passw0rd",
            "display_name": "  Dina Legal  ",
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["token_type"] == "bearer"
    assert data["access_token"]

    user = data["user"]
    assert user["username"] == "dina_dir"
    assert user["email"] == "dina@acme.co.id"
    assert user["role"] == "direktur"
    assert user["company_id"] == "comp_acme"
    assert user["company_slug"] == "acme"
    assert user["company_name"] == "Acme Corp"
    assert user["display_name"] == "Dina Legal"
    assert user["email_verified"] is True

    claims = jwt.decode(data["access_token"], auth.SECRET_KEY, algorithms=[auth.ALGORITHM])
    assert claims["sub"] == user["id"]
    assert claims["role"] == "direktur"
    assert claims["company_id"] == "comp_acme"

    assert tx_log[0][0] == "enter"
    assert tx_log[-1][0] == "commit"
    insert_sql, insert_params = next((s, p) for s, p in tx_log if s.startswith("INSERT INTO users"))
    assert "company_id" in insert_sql
    assert "email_verified" in insert_sql
    assert "TRUE" in insert_sql
    assert "comp_acme" in insert_params
    assert "direktur" in insert_params
    assert "Dina Legal" in insert_params

    assert any(
        "UPDATE company_invitations SET accepted_at = NOW()" in s
        and "accepted_at IS NULL" in s
        and "revoked_at IS NULL" in s
        and "expires_at > NOW()" in s
        and "RETURNING id" in s
        and p == ("inv_99",)
        for s, p in tx_log
    )
    assert len(audits) == 1
    assert audits[0][0][1] == "ACCEPT_INVITE"
    assert audits[0][1].get("company_id") == "comp_acme"
