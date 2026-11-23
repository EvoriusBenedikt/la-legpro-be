-- 033: Onboarding tutorial state on users.
-- Additive and idempotent: safe to run more than once; never drops data.
-- Fresh installs: applied automatically by postgres docker-entrypoint-initdb.d.
-- Existing installs:
--   Get-Content migrations\033_onboarding_state.sql | docker exec -i legpro-postgres psql -U legpro -d legpro

ALTER TABLE users ADD COLUMN IF NOT EXISTS onboarding_state JSONB;
UPDATE users SET onboarding_state = '{"disabled": true}'::jsonb WHERE onboarding_state IS NULL;
ALTER TABLE users ALTER COLUMN onboarding_state SET DEFAULT '{}'::jsonb;
ALTER TABLE users ALTER COLUMN onboarding_state SET NOT NULL;
