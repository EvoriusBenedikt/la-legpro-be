-- 037: Event-driven counterparty screening entities, results & workspace links (Phase 3)
-- Additive and idempotent: safe to run more than once; never drops data.

CREATE TABLE IF NOT EXISTS counterparty_entities (
    id TEXT PRIMARY KEY,
    canonical_name TEXT NOT NULL UNIQUE,
    raw_aliases TEXT[] NOT NULL DEFAULT '{}',
    last_screened_at TIMESTAMPTZ,
    ttl_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS counterparty_screenings (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES counterparty_entities(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'clear',
    match_confidence TEXT NOT NULL DEFAULT 'needs_verification',
    severity TEXT NOT NULL DEFAULT 'low',
    record_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_url TEXT,
    checked_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_counterparty_screenings_entity
    ON counterparty_screenings (entity_id, source, checked_at DESC);

CREATE TABLE IF NOT EXISTS workspace_counterparties (
    report_id TEXT NOT NULL,
    entity_id TEXT NOT NULL REFERENCES counterparty_entities(id) ON DELETE CASCADE,
    raw_name TEXT NOT NULL,
    muted_rescreen BOOLEAN NOT NULL DEFAULT FALSE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (report_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_workspace_counterparties_report
    ON workspace_counterparties (report_id);
