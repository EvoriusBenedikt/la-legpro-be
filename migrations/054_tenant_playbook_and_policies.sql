-- Migration 054: Tenant Playbook Rule Overrides, Golden Templates, Regulatory Packs, Retention & PII Redaction Policies
-- Additive and idempotent: safe to re-run on every launch.

-- 1. Per-tenant compliance rule overrides & risk reclassification
CREATE TABLE IF NOT EXISTS tenant_rule_overrides (
    company_id  TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    rule_key    TEXT NOT NULL,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    risk_level  TEXT NOT NULL DEFAULT 'medium',
    notes       TEXT,
    updated_by  TEXT REFERENCES users(id) ON DELETE SET NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (company_id, rule_key)
);

-- 2. Per-tenant golden contract templates
CREATE TABLE IF NOT EXISTS tenant_golden_templates (
    id              TEXT PRIMARY KEY,
    company_id      TEXT NOT NULL REFERENCES companies(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    contract_type   TEXT,
    filename        TEXT NOT NULL,
    extracted_text  TEXT NOT NULL DEFAULT '',
    uploaded_by     TEXT REFERENCES users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_tenant_golden_templates_company
    ON tenant_golden_templates (company_id, created_at DESC);

-- 3. Per-tenant regulatory packs, retention auto-purge & PII redaction policies
CREATE TABLE IF NOT EXISTS tenant_policies (
    company_id               TEXT PRIMARY KEY REFERENCES companies(id) ON DELETE CASCADE,
    active_regulatory_packs  TEXT[] NOT NULL DEFAULT ARRAY['general_corporate', 'data_privacy_it'],
    auto_purge_enabled       BOOLEAN NOT NULL DEFAULT FALSE,
    auto_purge_days          INTEGER NOT NULL DEFAULT 90,
    pii_masking_enabled      BOOLEAN NOT NULL DEFAULT FALSE,
    pii_mask_id_numbers      BOOLEAN NOT NULL DEFAULT TRUE,
    pii_mask_bank_details    BOOLEAN NOT NULL DEFAULT TRUE,
    pii_mask_person_names    BOOLEAN NOT NULL DEFAULT TRUE,
    pii_mask_contact_info    BOOLEAN NOT NULL DEFAULT TRUE,
    last_purge_at            TIMESTAMPTZ,
    last_purge_count         INTEGER NOT NULL DEFAULT 0,
    updated_by               TEXT REFERENCES users(id) ON DELETE SET NULL,
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);
