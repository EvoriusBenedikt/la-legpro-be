-- Migration 047: Add optional PDF page range columns to chunks for citation jump-to-page.
-- Idempotent: safe to re-run on every start.bat launch.

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS page_start INTEGER;
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS page_end   INTEGER;
