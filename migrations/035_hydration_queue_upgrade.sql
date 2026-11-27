-- 035: Auto-hydration queue lifecycle, priority claiming, SHA-256 dedup & extraction telemetry
-- Additive and idempotent: safe to run more than once; never drops data.

ALTER TABLE scraper_crawl_queue
    ADD COLUMN IF NOT EXISTS hydration_status TEXT NOT NULL DEFAULT 'queued',
    ADD COLUMN IF NOT EXISTS priority INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS attempt_count INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS file_sha256 TEXT,
    ADD COLUMN IF NOT EXISTS extraction_method TEXT,
    ADD COLUMN IF NOT EXISTS extraction_confidence DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS last_error TEXT,
    ADD COLUMN IF NOT EXISTS indexed_at TIMESTAMPTZ;

UPDATE scraper_crawl_queue
SET hydration_status = CASE
    WHEN status IN ('done', 'skipped_repealed', 'dedup_merged') THEN 'indexed'
    WHEN status = 'failed' THEN 'failed'
    ELSE 'queued'
END
WHERE hydration_status = 'queued'
  AND status IN ('done', 'skipped_repealed', 'dedup_merged', 'failed');

CREATE INDEX IF NOT EXISTS idx_scraper_crawl_queue_hydration
    ON scraper_crawl_queue (hydration_status, priority DESC, next_retry_at ASC, created_at ASC);
