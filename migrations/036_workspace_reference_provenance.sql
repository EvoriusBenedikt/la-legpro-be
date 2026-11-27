-- 036: Workspace reference provenance for catalog regulations & external URL imports (Phase 2)
-- Additive and idempotent: safe to run more than once; never drops data.

CREATE TABLE IF NOT EXISTS workspace_references (
    id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'internal_upload',
    regulation_id INT REFERENCES regulations(id) ON DELETE SET NULL,
    queue_id TEXT,
    upload_id TEXT,
    title TEXT,
    source_url TEXT,
    portal_label TEXT,
    legal_status_snapshot TEXT,
    last_verified_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_workspace_references_report
    ON workspace_references (report_id, user_id);

CREATE INDEX IF NOT EXISTS idx_workspace_references_reg
    ON workspace_references (regulation_id)
    WHERE regulation_id IS NOT NULL;
