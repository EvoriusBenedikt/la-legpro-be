-- Migration 050: SOP Studio tables (sop_templates & sop_runs) for Category 2 (Cases 8-12).
-- Idempotent: safe to re-run on every startup.

CREATE TABLE IF NOT EXISTS sop_templates (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT,
    source_filename TEXT,
    file_path TEXT,
    structure_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    style_reference_text TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sop_templates_user_created
    ON sop_templates (user_id, created_at DESC);

CREATE TABLE IF NOT EXISTS sop_runs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('draft', 'revise', 'compliance_matrix', 'template_draft', 'validate')),
    title TEXT,
    input_meta_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    result_json JSONB NOT NULL,
    draft_html TEXT,
    approval_status TEXT NOT NULL DEFAULT 'DRAFT_MEMERLUKAN_PERSETUJUAN',
    auto_approved BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_sop_runs_user_created
    ON sop_runs (user_id, created_at DESC);
