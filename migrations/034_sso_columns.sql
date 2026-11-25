-- Migration 034: Generic OIDC SSO identity columns & hybrid role tracking (idempotent)
ALTER TABLE users ADD COLUMN IF NOT EXISTS sso_provider TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS sso_sub TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS role_source VARCHAR(16) NOT NULL DEFAULT 'local';

CREATE UNIQUE INDEX IF NOT EXISTS idx_users_sso_identity
  ON users (sso_provider, sso_sub)
  WHERE sso_provider IS NOT NULL AND sso_sub IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_users_email_lower
  ON users (LOWER(email))
  WHERE email IS NOT NULL;
