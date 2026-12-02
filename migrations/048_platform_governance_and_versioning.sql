-- Migration 048: Platform governance, KB versioning, and hierarchical chunk metadata (Cases 18-24)
-- Idempotent: safe to re-run on every launch.

ALTER TABLE regulations ADD COLUMN IF NOT EXISTS document_group_id TEXT;
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS version_number INTEGER NOT NULL DEFAULT 1;
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS version_label TEXT NOT NULL DEFAULT 'v1.0';
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS effective_date DATE;
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS approval_status TEXT NOT NULL DEFAULT 'disahkan';
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS superseded_by_id INTEGER;
ALTER TABLE regulations ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_regulations_approval_status'
    ) THEN
        ALTER TABLE regulations
            ADD CONSTRAINT chk_regulations_approval_status
            CHECK (approval_status IN ('draft', 'disahkan', 'tidak_berlaku', 'dicabut'));
    END IF;
END $$;

UPDATE regulations
SET approval_status = CASE
    WHEN COALESCE(legal_status, '') = 'dicabut' OR COALESCE(status, '') ILIKE '%Dicabut%' THEN 'dicabut'
    WHEN COALESCE(status, '') = 'Tidak Berlaku' THEN 'tidak_berlaku'
    WHEN COALESCE(status, '') IN ('Menunggu Konfirmasi', 'Draft') THEN 'draft'
    ELSE approval_status
END
WHERE approval_status = 'disahkan'
  AND (
      COALESCE(legal_status, '') = 'dicabut'
      OR COALESCE(status, '') ILIKE '%Dicabut%'
      OR COALESCE(status, '') IN ('Tidak Berlaku', 'Menunggu Konfirmasi', 'Draft')
  );

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS section_path TEXT;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS version_label TEXT;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS approval_status TEXT NOT NULL DEFAULT 'disahkan';

CREATE INDEX IF NOT EXISTS idx_regulations_group_version
    ON regulations (document_group_id, version_number DESC);

CREATE INDEX IF NOT EXISTS idx_chunks_active_approval
    ON chunks (is_active_law, approval_status);
