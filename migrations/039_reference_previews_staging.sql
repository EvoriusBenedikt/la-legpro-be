-- 039: Stage -> Inspect -> Commit preview table & permanent markdown/stats on workspace_references
-- Additive and idempotent: safe to run more than once; never drops data.

CREATE TABLE IF NOT EXISTS reference_previews (
    id TEXT PRIMARY KEY,
    report_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    source_url_sanitized TEXT NOT NULL,
    fetch_url TEXT NOT NULL,
    normalized_url_hash VARCHAR(64) NOT NULL,
    file_sha256 VARCHAR(64),
    status TEXT NOT NULL DEFAULT 'fetching',
    detected_title TEXT,
    format VARCHAR(16),
    stats_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    raw_path TEXT,
    markdown_path TEXT,
    error_message TEXT,
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (NOW() + INTERVAL '30 minutes'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_reference_previews_owner
    ON reference_previews (id, user_id, report_id);

CREATE INDEX IF NOT EXISTS idx_reference_previews_cleanup
    ON reference_previews (status, expires_at);

ALTER TABLE workspace_references
    ADD COLUMN IF NOT EXISTS format VARCHAR(16),
    ADD COLUMN IF NOT EXISTS markdown_path TEXT,
    ADD COLUMN IF NOT EXISTS stats_json JSONB NOT NULL DEFAULT '{}'::jsonb;
