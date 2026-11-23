"""Onboarding tutorial state persistence and migration 033 tests."""
import pathlib
import pytest

from conftest import bearer
from services import pg_service

pytestmark = pytest.mark.db

MIGRATION_FILE = (
    pathlib.Path(__file__).resolve().parent.parent
    / "migrations"
    / "033_onboarding_state.sql"
)
PW = "Str0ng!Passw0rd"


def apply_migration():
    """Apply migration 033 to the active database."""
    sql = MIGRATION_FILE.read_text(encoding="utf-8")
    with pg_service.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql)


def test_migration_033_is_idempotent_and_not_null():
    assert MIGRATION_FILE.exists(), f"Missing {MIGRATION_FILE}"
    apply_migration()
    apply_migration()
    row = pg_service.query_one(
        "SELECT column_name, column_default, is_nullable, data_type "
        "FROM information_schema.columns "
        "WHERE table_name = 'users' AND column_name = 'onboarding_state'"
    )
    assert row is not None
    assert row["is_nullable"] == "NO"
    assert row["data_type"] == "jsonb"
    assert "{}" in str(row["column_default"])


def test_new_user_get_onboarding_defaults(client):
    apply_migration()
    reg = client.post(
        "/api/auth/register",
        json={"username": "newbie", "email": "newbie@example.test", "password": PW},
    )
    assert reg.status_code == 200
    token = reg.json()["access_token"]

    res = client.get("/api/auth/onboarding", headers=bearer(token))
    assert res.status_code == 200
    assert res.json() == {"onboarding_state": {"disabled": False, "tours": {}}}


def test_put_then_get_onboarding_roundtrip(client, make_user, login):
    apply_migration()
    make_user("alice")
    token = login("alice", PW).json()["access_token"]

    payload = {
        "disabled": False,
        "tours": {
            "shell": {
                "status": "completed",
                "version": 1,
                "at": "2026-11-23T06:00:00Z",
            }
        },
    }
    put_res = client.put("/api/auth/onboarding", headers=bearer(token), json=payload)
    assert put_res.status_code == 200
    assert put_res.json() == {"onboarding_state": payload}

    get_res = client.get("/api/auth/onboarding", headers=bearer(token))
    assert get_res.status_code == 200
    assert get_res.json() == {"onboarding_state": payload}


def test_put_rejects_invalid_onboarding_payloads(client):
    apply_migration()
    reg = client.post(
        "/api/auth/register",
        json={"username": "validator", "email": "validator@example.test", "password": PW},
    )
    token = reg.json()["access_token"]
    h = bearer(token)

    bad_key = client.put(
        "/api/auth/onboarding",
        headers=h,
        json={"disabled": False, "tours": {"../x": {"status": "completed", "version": 1}}},
    )
    assert bad_key.status_code == 422

    bad_status = client.put(
        "/api/auth/onboarding",
        headers=h,
        json={"disabled": False, "tours": {"shell": {"status": "paused", "version": 1}}},
    )
    assert bad_status.status_code == 422

    too_many = {
        f"tour-{i}": {"status": "completed", "version": 1}
        for i in range(51)
    }
    over_limit = client.put(
        "/api/auth/onboarding",
        headers=h,
        json={"disabled": False, "tours": too_many},
    )
    assert over_limit.status_code == 422


def test_onboarding_requires_token(client):
    apply_migration()
    get_res = client.get("/api/auth/onboarding")
    put_res = client.put("/api/auth/onboarding", json={"disabled": True, "tours": {}})
    assert get_res.status_code in (401, 403)
    assert put_res.status_code in (401, 403)
