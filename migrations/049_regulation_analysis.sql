-- Migration 049: Add effective_date column to regulations for future-effective / belum_berlaku status resolution.
-- Idempotent: safe to re-run on every start.bat launch.

ALTER TABLE regulations ADD COLUMN IF NOT EXISTS effective_date DATE;
