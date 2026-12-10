-- Migration 057: SOP Studio v2 versioning, document hierarchy, review stages & section comments.
-- Idempotent: safe to re-run on every startup.

ALTER TABLE sop_runs
    ADD COLUMN IF NOT EXISTS parent_run_id TEXT REFERENCES sop_runs(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS version_number INTEGER NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS document_level VARCHAR(32) NOT NULL DEFAULT 'SOP',
    ADD COLUMN IF NOT EXISTS review_stage VARCHAR(32) NOT NULL DEFAULT 'DRAFT_AWAL',
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

CREATE INDEX IF NOT EXISTS idx_sop_runs_parent_run_id
    ON sop_runs (parent_run_id);

CREATE TABLE IF NOT EXISTS sop_run_comments (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES sop_runs(id) ON DELETE CASCADE,
    section_key VARCHAR(128) NOT NULL,
    user_id TEXT NOT NULL,
    comment_text TEXT NOT NULL,
    resolved BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sop_run_comments_run_id
    ON sop_run_comments (run_id, created_at ASC);
