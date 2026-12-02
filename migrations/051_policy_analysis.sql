-- Migration 051: Policy conflict/duplication & regulatory impact analysis
-- Additive and idempotent: safe to run more than once; never drops data.

ALTER TABLE workspace_references
    ADD COLUMN IF NOT EXISTS doc_hierarchy TEXT,
    ADD COLUMN IF NOT EXISTS doc_status TEXT DEFAULT 'berlaku',
    ADD COLUMN IF NOT EXISTS effective_date DATE,
    ADD COLUMN IF NOT EXISTS doc_version TEXT;

CREATE TABLE IF NOT EXISTS policy_analysis_runs (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL,
    report_id TEXT,
    analysis_type TEXT NOT NULL CHECK (analysis_type IN ('conflict_duplication', 'impact_analysis')),
    input_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    result_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_policy_analysis_runs_user_created
    ON policy_analysis_runs (user_id, created_at DESC);
