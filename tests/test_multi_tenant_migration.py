from pathlib import Path
import re

MIGRATION_PATH = Path(__file__).resolve().parents[1] / "migrations" / "052_multi_tenant_companies.sql"


def test_migration_052_contains_required_ddl_and_backfill():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS companies" in sql
    assert "CREATE TABLE IF NOT EXISTS company_invitations" in sql
    assert "ADD COLUMN IF NOT EXISTS company_id" in sql
    assert "lintasarta.co.id" in sql
    assert "SET role = 'super_admin' WHERE lower(role) = 'dewa'" in sql


def test_migration_052_tables_columns_indexes_and_backfill_contract():
    sql = MIGRATION_PATH.read_text(encoding="utf-8")
    normalized = " ".join(sql.split()).lower()

    # companies table & LOWER(slug) index
    for col in ("id text primary key", "name text not null", "slug text not null unique", "domains text[] not null default '{}'", "is_active boolean not null default true"):
        assert col in normalized
    assert re.search(r"create\s+(unique\s+)?index\s+if\s+not\s+exists\s+\w+\s+on\s+companies\s*\(\s*lower\(slug\)\s*\)", normalized)

    # company_invitations table & company_id index
    for col in (
        "company_id text not null references companies(id) on delete cascade",
        "email text not null",
        "role text not null",
        "token_hash text not null unique",
        "invited_by text references users(id) on delete set null",
        "expires_at timestamptz not null",
        "accepted_at timestamptz",
        "revoked_at timestamptz",
    ):
        assert col in normalized
    assert re.search(r"create\s+index\s+if\s+not\s+exists\s+\w+\s+on\s+company_invitations\s*\(\s*company_id\s*\)", normalized)

    # company_id column + index on all four existing tables
    for table in ("users", "audit_logs", "ai_qa_audit_logs", "access_grants"):
        assert re.search(
            rf"alter\s+table\s+{table}\s+add\s+column\s+if\s+not\s+exists\s+company_id\s+text\s+references\s+companies\(id\)\s+on\s+delete\s+set\s+null",
            normalized,
        ), f"Missing company_id ALTER TABLE for {table}"
        assert re.search(
            rf"create\s+index\s+if\s+not\s+exists\s+\w+\s+on\s+{table}\s*\(\s*company_id\s*\)",
            normalized,
        ), f"Missing company_id index for {table}"

    # Default Lintasarta seed
    assert "'comp_lintasarta'" in sql
    assert "'Lintasarta'" in sql
    assert "'lintasarta'" in sql
    assert "ARRAY['lintasarta.co.id']" in sql
    assert "ON CONFLICT (slug) DO NOTHING" in sql

    # Personal email domains & role preservation
    for domain in ("gmail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com"):
        assert f"'{domain}'" in normalized
    assert "super_admin" in normalized
    assert "insinyur ti" in normalized
    assert "'pengguna'" in normalized

    # Backfill audit_logs, ai_qa_audit_logs, access_grants from users
    assert re.search(r"update\s+audit_logs\b.*\bfrom\s+users\b", normalized)
    assert re.search(r"update\s+ai_qa_audit_logs\b.*\bfrom\s+users\b", normalized)
    assert re.search(r"update\s+access_grants\b.*\bfrom\s+users\b", normalized)
