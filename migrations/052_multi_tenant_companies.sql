-- Migration 052: Multi-tenant companies, invitations, super_admin role rename, and backfill
-- Additive and idempotent: safe to re-run on every launch.

-- 1. Create companies and company_invitations tables + indexes
CREATE TABLE IF NOT EXISTS companies (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    slug       TEXT NOT NULL UNIQUE,
    domains    TEXT[] NOT NULL DEFAULT '{}',
    is_active  BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_companies_slug_lower
    ON companies (LOWER(slug));

CREATE TABLE IF NOT EXISTS company_invitations (
    id          TEXT PRIMARY KEY,
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    email       TEXT NOT NULL,
    role        TEXT NOT NULL,
    token_hash  TEXT NOT NULL UNIQUE,
    invited_by  TEXT REFERENCES users(id) ON DELETE SET NULL,
    expires_at  TIMESTAMPTZ NOT NULL,
    accepted_at TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_company_invitations_company_id
    ON company_invitations (company_id);

CREATE INDEX IF NOT EXISTS idx_company_invitations_email_lower
    ON company_invitations (LOWER(email));

-- 2. Add nullable company_id columns + indexes on users, audit_logs, ai_qa_audit_logs, access_grants
ALTER TABLE users
    ADD COLUMN IF NOT EXISTS company_id TEXT REFERENCES companies(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_users_company_id
    ON users (company_id);

ALTER TABLE audit_logs
    ADD COLUMN IF NOT EXISTS company_id TEXT REFERENCES companies(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_audit_logs_company_id
    ON audit_logs (company_id);

ALTER TABLE ai_qa_audit_logs
    ADD COLUMN IF NOT EXISTS company_id TEXT REFERENCES companies(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_ai_qa_audit_logs_company_id
    ON ai_qa_audit_logs (company_id);

ALTER TABLE access_grants
    ADD COLUMN IF NOT EXISTS company_id TEXT REFERENCES companies(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_access_grants_company_id
    ON access_grants (company_id);

-- 3. Seed default company Lintasarta (idempotent)
INSERT INTO companies (id, name, slug, domains, is_active)
SELECT 'comp_lintasarta', 'Lintasarta', 'lintasarta', ARRAY['lintasarta.co.id'], TRUE
WHERE NOT EXISTS (
    SELECT 1 FROM companies WHERE id = 'comp_lintasarta' OR LOWER(slug) = 'lintasarta'
)
ON CONFLICT (slug) DO NOTHING;

-- 4. Rename legacy dewa role to super_admin
UPDATE users SET role = 'super_admin' WHERE lower(role) = 'dewa';

-- 5. Backfill corporate-domain users to Lintasarta; keep personal-email users unscoped
UPDATE users
SET company_id = 'comp_lintasarta'
WHERE company_id IS NULL
  AND EXISTS (SELECT 1 FROM companies WHERE id = 'comp_lintasarta')
  AND email IS NOT NULL
  AND position('@' IN email) > 0
  AND lower(split_part(btrim(email), '@', 2)) <> ''
  AND lower(split_part(btrim(email), '@', 2)) NOT IN (
      'gmail.com', 'yahoo.com', 'outlook.com', 'hotmail.com', 'icloud.com'
  );

UPDATE users
SET role = 'pengguna'
WHERE company_id IS NULL
  AND email IS NOT NULL
  AND position('@' IN email) > 0
  AND lower(split_part(btrim(email), '@', 2)) IN (
      'gmail.com', 'yahoo.com', 'outlook.com', 'hotmail.com', 'icloud.com'
  )
  AND lower(COALESCE(role, 'pengguna')) NOT IN ('pengguna', 'super_admin', 'insinyur ti');

-- 6. Backfill audit_logs, ai_qa_audit_logs, and access_grants from users.company_id
UPDATE audit_logs a
SET company_id = u.company_id
FROM users u
WHERE a.company_id IS NULL
  AND a.user_id = u.id
  AND u.company_id IS NOT NULL;

UPDATE ai_qa_audit_logs q
SET company_id = u.company_id
FROM users u
WHERE q.company_id IS NULL
  AND q.user_id = u.id
  AND u.company_id IS NOT NULL;

UPDATE access_grants ag
SET company_id = u.company_id
FROM users u
WHERE ag.company_id IS NULL
  AND ag.granted_to = u.id
  AND u.company_id IS NOT NULL;
