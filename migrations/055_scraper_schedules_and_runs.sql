-- 055: Scraper schedule configuration & run history log
-- Additive and idempotent: safe to run more than once.

CREATE TABLE IF NOT EXISTS scraper_schedules (
    job_key TEXT PRIMARY KEY,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    cadence TEXT NOT NULL DEFAULT 'daily',
    day_of_week SMALLINT NOT NULL DEFAULT 0,
    run_hour SMALLINT NOT NULL DEFAULT 2,
    run_minute SMALLINT NOT NULL DEFAULT 0,
    last_run_at TIMESTAMPTZ,
    last_status TEXT,
    last_error TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by TEXT
);

INSERT INTO scraper_schedules (job_key, enabled, cadence, day_of_week, run_hour, run_minute)
VALUES
    ('delta_poller', TRUE, 'daily', 0, 2, 0),
    ('jdih_batch', FALSE, 'weekly', 6, 3, 0)
ON CONFLICT (job_key) DO NOTHING;

CREATE TABLE IF NOT EXISTS scraper_run_history (
    id TEXT PRIMARY KEY,
    job_key TEXT NOT NULL,
    trigger_type TEXT NOT NULL DEFAULT 'manual',
    triggered_by TEXT,
    status TEXT NOT NULL DEFAULT 'running',
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    summary_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    details_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    error_message TEXT
);

CREATE INDEX IF NOT EXISTS idx_scraper_run_history_started
    ON scraper_run_history (started_at DESC);

CREATE INDEX IF NOT EXISTS idx_scraper_run_history_job
    ON scraper_run_history (job_key, started_at DESC);
