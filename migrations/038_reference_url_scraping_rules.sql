-- 038: Workspace-scoped Reference Base URL scraping lifecycle, dedup & quota tracking
-- Additive and idempotent: safe to run more than once; never drops data.

ALTER TABLE workspace_references
    ADD COLUMN IF NOT EXISTS source_url_sanitized TEXT,
    ADD COLUMN IF NOT EXISTS normalized_url_hash VARCHAR(64),
    ADD COLUMN IF NOT EXISTS file_sha256 VARCHAR(64),
    ADD COLUMN IF NOT EXISTS local_path TEXT,
    ADD COLUMN IF NOT EXISTS status TEXT NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS error_message TEXT,
    ADD COLUMN IF NOT EXISTS fetched_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_workspace_references_url_dedup
    ON workspace_references (report_id, normalized_url_hash)
    WHERE normalized_url_hash IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_workspace_references_sha256
    ON workspace_references (report_id, file_sha256)
    WHERE file_sha256 IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_workspace_references_status
    ON workspace_references (report_id, status);
