-- Migration 053: AI Metering, Quotas, Plan Tiers, and IDR Unit-Cost Configuration
-- Additive and idempotent: safe to re-run on every launch.

-- 1. Per-tenant quota & tier settings
CREATE TABLE IF NOT EXISTS company_quotas (
    company_id              TEXT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    tier                    TEXT NOT NULL DEFAULT 'starter',
    monthly_docs_limit      INTEGER,
    monthly_ocr_pages_limit INTEGER,
    monthly_tokens_limit    BIGINT,
    soft_cap_pct            INTEGER NOT NULL DEFAULT 80,
    enforce_hard_cap        BOOLEAN NOT NULL DEFAULT FALSE,
    updated_by              TEXT REFERENCES users(id) ON DELETE SET NULL,
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. Global IDR unit-cost & default soft-cap configuration (singleton row id = 1)
CREATE TABLE IF NOT EXISTS metering_config (
    id                        INTEGER PRIMARY KEY DEFAULT 1,
    idr_per_1k_input_tokens   DOUBLE PRECISION NOT NULL DEFAULT 15.0,
    idr_per_1k_output_tokens  DOUBLE PRECISION NOT NULL DEFAULT 60.0,
    idr_per_ocr_page          DOUBLE PRECISION NOT NULL DEFAULT 150.0,
    idr_per_document          DOUBLE PRECISION NOT NULL DEFAULT 500.0,
    default_soft_cap_pct      INTEGER NOT NULL DEFAULT 80,
    updated_by                TEXT REFERENCES users(id) ON DELETE SET NULL,
    updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);

INSERT INTO metering_config (id)
VALUES (1)
ON CONFLICT (id) DO NOTHING;

-- 3. Append-only AI usage events per tenant
CREATE TABLE IF NOT EXISTS ai_usage_events (
    id            BIGSERIAL PRIMARY KEY,
    company_id    TEXT REFERENCES companies(id) ON DELETE SET NULL,
    user_id       TEXT REFERENCES users(id) ON DELETE SET NULL,
    event_type    TEXT NOT NULL,
    model_name    TEXT,
    docs_count    INTEGER NOT NULL DEFAULT 0,
    ocr_pages     INTEGER NOT NULL DEFAULT 0,
    input_tokens  BIGINT NOT NULL DEFAULT 0,
    output_tokens BIGINT NOT NULL DEFAULT 0,
    total_tokens  BIGINT NOT NULL DEFAULT 0,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ai_usage_events_company_created
    ON ai_usage_events (company_id, created_at DESC);
